# /// script
# requires-python = ">=3.12"
# dependencies = ["chdb==4.5.1", "chdb-core==26.11.1", "pyyaml==6.0.3"]
# ///
"""Run the documented poll against local ClickHouse with `uv run check_poll_events.py`."""

import json
import unittest
from pathlib import Path

import yaml
from chdb.session import Session

CLIENT = "test.apps.googleusercontent.com"
DANA = "dana@example.invalid"
LEE = "lee@example.invalid"
MAIL = "https://www.googleapis.com/auth/gmail.readonly"
T1 = "2026-01-01T12:00:00Z"
T2 = "2026-01-01T12:01:00Z"


def activity(actor, scopes, *, stage="authorize", time=T1, client=CLIENT):
    params = [
        {"name": "client_id", "value": client},
        {"name": "app_name", "value": "Example app"},
    ]
    if scopes is not None:
        params.append({"name": "scope", "multiValue": scopes})
    return {
        "actor": {"email": actor},
        "id": {"applicationName": "token", "time": time},
        "events": [{"name": stage, "parameters": params}],
    }


def poll(*records):
    workflow = Path(__file__).with_name("workflow.md").read_text()
    section = workflow.split("### poll_events\n", 1)[1]
    [step] = yaml.safe_load(section.split("```yaml\n", 1)[1].split("\n```", 1)[0])
    query = step["args"]["payload"]["query"].replace("<workspace-token-logs>", "logs")
    query = query.replace("${{ TRIGGER.lookback_minutes }}", "15")
    with Session() as db:
        db.query(
            "CREATE TABLE logs (rawLog String, receivedAt DateTime DEFAULT now()) ENGINE=Memory"
        )
        rows = [json.dumps({"rawLog": json.dumps(record)}) for record in records]
        db.query("INSERT INTO logs FORMAT JSONEachRow\n" + "\n".join(rows))
        result = db.query(query, "JSONEachRow").bytes().splitlines()
    prompts = {}
    for row in result:
        header, payload = json.loads(row)["review_prompt"].split("\n", 1)
        body = json.loads(payload)
        assert (
            header == f"OAuth app lifecycle {body['primary_user']}|{body['client_id']}"
        )
        assert body["client_id"] not in prompts
        prompts[body["client_id"]] = body
    return prompts


def observations(body):
    return [
        (e["actor"], e["stage"], e["event_time"], e["scopes"])
        for e in body["scope_events"]
    ]


class PollEventsTest(unittest.TestCase):
    def test_same_app_scopes_different_personal_grants(self):
        lee = activity(LEE, ["openid", MAIL], time=T2)
        for dana_scopes in (["openid"], ["openid", MAIL]):
            with self.subTest(dana_scopes=dana_scopes):
                body = poll(activity(DANA, dana_scopes), lee)[CLIENT]
                self.assertEqual(set(body["scopes"].split(",")), {"openid", MAIL})
                self.assertEqual(set(body["users"].split(",")), {DANA, LEE})
                self.assertIs(body["scope_events_complete"], True)
                self.assertCountEqual(
                    observations(body),
                    [
                        (DANA, "authorize", T1, sorted(dana_scopes)),
                        (LEE, "authorize", T2, sorted(["openid", MAIL])),
                    ],
                )

    def test_request_and_authorization_stay_separate_across_repeated_events(self):
        request = activity(DANA, [MAIL], stage="request")
        # Workspace can deliver several events inside a single activity.
        request["events"] += activity(DANA, ["openid"])["events"]
        grant = activity(DANA.upper(), ["openid", MAIL], time=T2)
        repeated = activity(DANA, [MAIL, "openid", "openid"], time=T2)
        body = poll(request, grant, grant, repeated)[CLIENT]
        self.assertEqual(body["primary_user"], DANA)
        self.assertEqual(body["authorized_users"], DANA)
        self.assertEqual(body["requested_users"], DANA)
        self.assertEqual(body["event_time"], T2)
        self.assertCountEqual(
            observations(body),
            [
                (DANA, "request", T1, [MAIL]),
                (DANA, "authorize", T1, ["openid"]),
                (DANA, "authorize", T2, sorted(["openid", MAIL])),
            ],
        )

    def test_incomplete_evidence_and_explicit_empty_list(self):
        empty = poll(activity(LEE, []))[CLIENT]
        self.assertIs(empty["scope_events_complete"], True)
        self.assertEqual(observations(empty), [(LEE, "authorize", T1, [])])
        duplicate_scopes = activity(DANA, ["openid"])
        duplicate_scopes["events"][0]["parameters"].append(
            {"name": "scope", "multiValue": [MAIL]}
        )
        ambiguous_client = activity(DANA, ["openid"])
        ambiguous_client["events"][0]["parameters"].append(
            {"name": "client_id", "value": "other.apps.googleusercontent.com"}
        )
        for incomplete in (
            activity(DANA, None),
            activity(DANA, "openid"),
            activity(DANA, ["openid", None]),
            activity(DANA, [" "]),
            activity("", [MAIL]),
            activity(123, [MAIL]),
            activity(DANA, [MAIL], time=""),
            activity(DANA, [MAIL], time={"value": T1}),
            duplicate_scopes,
            ambiguous_client,
        ):
            with self.subTest(incomplete=incomplete):
                body = poll(incomplete, activity(LEE, []))[CLIENT]
                self.assertIs(body["scope_events_complete"], False)
                self.assertEqual(observations(body), [(LEE, "authorize", T1, [])])

    def test_valid_event_times_keep_the_source_offset_and_fraction(self):
        times = (
            "2024-02-29T12:00:00Z",
            "2024-02-29T12:00:00+00:00",
            "2024-02-29T12:00:00.123Z",
            "2024-02-29T17:30:00.123456+05:30",
            "2024-02-29T04:00:00.123456789-08:00",
            "2024-02-29t12:00:00.1z",
        )
        body = poll(*(activity(DANA, [MAIL], time=time) for time in times))[CLIENT]
        self.assertIs(body["scope_events_complete"], True)
        self.assertCountEqual(
            observations(body), [(DANA, "authorize", time, [MAIL]) for time in times]
        )

    def test_mixed_event_times_keep_only_the_valid_observation(self):
        body = poll(
            activity(DANA, [MAIL], time="not-a-time"),
            activity(LEE, ["openid"], time=T2),
        )[CLIENT]
        self.assertIs(body["scope_events_complete"], False)
        self.assertEqual(observations(body), [(LEE, "authorize", T2, ["openid"])])
        self.assertEqual(set(body["scopes"].split(",")), {MAIL, "openid"})

    def test_all_invalid_event_times_leave_the_app_in_the_poll(self):
        times = (
            "2026-99-99T99:99:99Z",
            "2026-02-29T12:00:00Z",
            "2026-04-31T12:00:00Z",
            "2026-01-01T24:00:00Z",
            "2026-01-01T12:00:00+24:00",
            "2026-01-01T12:00:00-01:60",
            "2026-01-01T12:00:00.Z",
            "2026-01-01T12:00:00Zextra",
            "2026-01-01T12:00:00",
            "2026-01-01",
            "1767225600",
        )
        body = poll(*(activity(DANA, [MAIL], time=time) for time in times))[CLIENT]
        self.assertIs(body["scope_events_complete"], False)
        self.assertEqual(observations(body), [])
        self.assertEqual(body["users"], DANA)
        self.assertEqual(body["scopes"], MAIL)

    def test_single_user_and_app_fan_out(self):
        other = "other.apps.googleusercontent.com"
        prompts = poll(activity(DANA, ["openid"]), activity(LEE, [MAIL], client=other))
        self.assertEqual(set(prompts), {CLIENT, other})
        body = prompts[CLIENT]
        self.assertEqual(body["scope_count"], "1")
        self.assertEqual(body["scopes"], "openid")
        self.assertEqual(body["stages"], "authorize")
        self.assertEqual(body["requested_users"], "")
        self.assertEqual(body["primary_user"], DANA)
        self.assertEqual(observations(body), [(DANA, "authorize", T1, ["openid"])])

    def test_capped_evidence_preserves_the_app_summary(self):
        for count, complete in [(20, True), (21, False)]:
            with self.subTest(count=count):
                people = [f"person{i}@example.invalid" for i in range(count)]
                records = [activity(person, ["openid"]) for person in people]
                body = poll(*records, records[0])[CLIENT]
                self.assertEqual(set(body["users"].split(",")), set(people))
                self.assertIs(body["scope_events_complete"], complete)
                self.assertEqual(len(body["scope_events"]), 20)
                self.assertTrue(
                    all(
                        person in people
                        and (stage, time, scopes) == ("authorize", T1, ["openid"])
                        for person, stage, time, scopes in observations(body)
                    )
                )

    def test_poll_keeps_one_overflow_row_for_the_scatter_guard(self):
        prompts = poll(
            *(
                activity(DANA, ["openid"], client=f"app{i}.apps.googleusercontent.com")
                for i in range(202)
            )
        )
        self.assertEqual(len(prompts), 201)


if __name__ == "__main__":
    unittest.main()

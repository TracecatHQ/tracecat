"use client"

import { ChevronDownIcon } from "lucide-react"
import { type ComponentType, useState } from "react"
import type {
  EventSourceCreate,
  EventSourceKind,
  EventSourceRead,
  ManagedSnsSettingsRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CopyableValue } from "@/components/triggers/object-storage/copyable-value"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { toast } from "@/components/ui/use-toast"
import {
  useManagedSnsSettings,
  useTriggerMutations,
} from "@/hooks/use-triggers"
import { useWorkspaceId } from "@/providers/workspace-id"

/** The settings of a new event source, a union over source kinds. */
export type EventSourceConfig = EventSourceCreate["config"]

/** The provider-specific fields of a new source, as typed so far. */
export type ProviderDraft = Record<string, string>

/** Props the object storage form passes to a provider's new-source fields. */
export interface ProviderFieldsProps {
  draft: ProviderDraft
  onDraftChange: (draft: ProviderDraft) => void
  disabled: boolean
}

/** Props the event source panel passes to a provider's setup steps. */
export interface ProviderSetupProps {
  workspaceId: string
  source: EventSourceRead
}

/**
 * Everything the object storage UI needs to know about one storage provider:
 * how its events reach Tracecat (the event source kind), the fields to create
 * a source, how to describe a source, and how to set the feed up. The trigger
 * form, the event source panel and the lists read only this.
 */
export interface EventSourceProviderDefinition {
  kind: EventSourceKind
  /** Shown in the provider picker, for example "Amazon S3 (via SNS)". */
  label: string
  /** The fields' starting values. */
  emptyDraft: ProviderDraft
  Fields: ComponentType<ProviderFieldsProps>
  /** The API config for a draft, or an error message to show. */
  buildConfig: (draft: ProviderDraft) => EventSourceConfig | string
  /** One line naming where a source's events come from. */
  describeSource: (source: EventSourceRead) => string
  /**
   * Who calls the endpoint URL, for "the URL ... delivers to". `null` when
   * Tracecat subscribes its own feed, so the source shows no endpoint URL.
   */
  sender: string | null
  /** Extra sentence for the delete confirmation, if deleting does more. */
  deleteNote?: string
  Setup: ComponentType<ProviderSetupProps>
}

/** Single-quote a value for a POSIX shell command line. */
export function shellQuote(value: string): string {
  return `'${value.replaceAll("'", `'"'"'`)}'`
}

function SnsFields({ draft, onDraftChange, disabled }: ProviderFieldsProps) {
  return (
    <>
      <Input
        aria-label="SNS topic ARN"
        className="font-mono text-xs"
        placeholder="arn:aws:sns:us-east-1:123456789012:bucket-events"
        value={draft.topicArn ?? ""}
        required
        disabled={disabled}
        onChange={(event) =>
          onDraftChange({ ...draft, topicArn: event.target.value })
        }
      />
      <p className="text-xs text-muted-foreground">
        The standard SNS topic your bucket publishes object events to. FIFO
        topics can't deliver to HTTPS endpoints.
      </p>
      <Input
        aria-label="S3 bucket"
        className="font-mono text-xs"
        placeholder="Bucket name or ARN (optional)"
        value={draft.bucket ?? ""}
        disabled={disabled}
        onChange={(event) =>
          onDraftChange({ ...draft, bucket: event.target.value })
        }
      />
      <p className="text-xs text-muted-foreground">
        Accept events for this bucket only. Leave empty to accept every bucket
        that publishes to the topic. Keep the topic policy's bucket and account
        conditions too: the pin reads the bucket named in each message.
      </p>
    </>
  )
}

/** The source's bucket pin: shown to everyone, changed with trigger:update. */
function SnsBucketPin({ workspaceId, source }: ProviderSetupProps) {
  const canUpdate = useScopeCheck("trigger:update")
  const { updateEventSource } = useTriggerMutations(workspaceId)
  const saved = source.config.bucket ?? ""
  const [bucket, setBucket] = useState(saved)
  if (source.config.kind !== "aws_sns") {
    return null
  }
  const topicArn = source.config.topic_arn
  const changed = bucket.trim() !== saved

  async function save(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const pin = bucket.trim()
    try {
      const updated = await updateEventSource.mutateAsync({
        sourceId: source.id,
        requestBody: {
          config: {
            kind: "aws_sns",
            topic_arn: topicArn,
            bucket: pin || null,
          },
        },
      })
      // The API saves an ARN as the bucket name.
      setBucket(updated.config.bucket ?? "")
    } catch (err) {
      toast({
        title: pin ? "Couldn't pin the bucket" : "Couldn't clear the bucket",
        description: describeTriggerError(err),
        variant: "destructive",
      })
    }
  }

  return (
    <form className="space-y-2" onSubmit={save}>
      <p className="text-xs font-medium">Bucket</p>
      {canUpdate === true ? (
        <div className="flex gap-2">
          <Input
            aria-label="Pinned S3 bucket"
            className="font-mono text-xs"
            placeholder="Any bucket (name or ARN to pin one)"
            value={bucket}
            disabled={updateEventSource.isPending}
            onChange={(event) => setBucket(event.target.value)}
          />
          <Button
            type="submit"
            size="sm"
            variant="outline"
            disabled={!changed || updateEventSource.isPending}
          >
            {bucket.trim() || !saved ? "Save" : "Clear"}
          </Button>
        </div>
      ) : (
        <p className="font-mono text-xs text-muted-foreground">
          {saved || "Any bucket"}
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        {saved
          ? `Events for any bucket other than ${saved} are refused.`
          : "Every bucket that publishes to the topic is accepted."}
      </p>
      {saved ? (
        <p className="text-xs text-muted-foreground">
          The pin reads the bucket named in each message. Keep the topic
          policy's bucket and account conditions too.
        </p>
      ) : null}
    </form>
  )
}

function SnsSetup({ workspaceId, source }: ProviderSetupProps) {
  if (source.config.kind !== "aws_sns") {
    return null
  }
  const subscribeCommand = source.endpoint_url
    ? `aws sns subscribe --topic-arn ${shellQuote(source.config.topic_arn)} --protocol https --notification-endpoint ${shellQuote(source.endpoint_url)}`
    : null
  return (
    <div className="space-y-6">
      <SnsBucketPin
        // Remount on another source or a new saved value, so the field
        // starts from what is saved.
        key={`${source.id}:${source.config.bucket ?? ""}`}
        workspaceId={workspaceId}
        source={source}
      />
      <SetupSteps
        // Each source starts from its own subscription state.
        key={source.id}
        confirmed={source.subscription_status === "confirmed"}
      >
        <ol className="list-decimal space-y-1.5 pl-4 text-xs text-muted-foreground">
          <li>
            Send the bucket's object created events to this topic (S3 event
            notifications).
          </li>
          <li>
            Subscribe the endpoint URL to the topic with the HTTPS protocol. The
            state above changes to confirmed once the subscription is confirmed.
          </li>
          <li>
            Leave raw message delivery off, so SNS sends its signed message
            envelope rather than the bare S3 event.
          </li>
          <li>
            Set a delivery retry policy that keeps retrying for 1 hour, so a
            short outage doesn't drop events.
          </li>
          <li>
            Add a dead-letter queue (SQS) to the subscription to keep the events
            SNS gives up on.
          </li>
        </ol>
        {subscribeCommand ? (
          <CopyableValue
            value={subscribeCommand}
            toastMessage="Command copied"
          />
        ) : null}
      </SetupSteps>
    </div>
  )
}

/**
 * A provider's setup steps: open while the subscription is pending, closed
 * once it is confirmed. Opening them again doesn't change the state.
 */
function SetupSteps({
  confirmed,
  children,
}: {
  confirmed: boolean
  children: React.ReactNode
}) {
  const [open, setOpen] = useState(!confirmed)
  // Close once a pending subscription is confirmed while the page is open.
  const [wasConfirmed, setWasConfirmed] = useState(confirmed)
  if (confirmed !== wasConfirmed) {
    setWasConfirmed(confirmed)
    setOpen(!confirmed)
  }
  return (
    <Collapsible open={open} onOpenChange={setOpen} className="space-y-2">
      <CollapsibleTrigger className="group flex items-center gap-1.5 text-xs font-medium">
        <ChevronDownIcon className="size-3.5 text-muted-foreground transition-transform group-data-[state=closed]:-rotate-90" />
        Setup steps
        {confirmed ? (
          <span className="font-normal text-muted-foreground">
            · done, the subscription is confirmed
          </span>
        ) : null}
      </CollapsibleTrigger>
      <CollapsibleContent className="space-y-2">{children}</CollapsibleContent>
    </Collapsible>
  )
}

const AWS_ACCOUNT_ID_RE = /^[0-9]{12}$/

/** Whether `settings` let this deployment create managed SNS sources. */
export function isManagedSnsAvailable(
  settings: ManagedSnsSettingsRead | undefined
): boolean {
  return Boolean(settings?.enabled && settings.allowed_regions.length > 0)
}

/** The bucket and account fields, shared by the create and edit forms. */
function ManagedSnsBucketFields({
  bucket,
  awsAccountId,
  disabled,
  onChange,
}: {
  bucket: string
  awsAccountId: string
  disabled: boolean
  onChange: (next: { bucket: string; awsAccountId: string }) => void
}) {
  return (
    <>
      <Input
        aria-label="S3 bucket"
        className="font-mono text-xs"
        placeholder="Bucket name or ARN"
        value={bucket}
        required
        disabled={disabled}
        onChange={(event) =>
          onChange({ bucket: event.target.value, awsAccountId })
        }
      />
      <Input
        aria-label="AWS account ID"
        className="font-mono text-xs"
        placeholder="AWS account ID that owns the bucket (12 digits)"
        inputMode="numeric"
        maxLength={12}
        value={awsAccountId}
        required
        disabled={disabled}
        onChange={(event) =>
          onChange({ bucket, awsAccountId: event.target.value })
        }
      />
    </>
  )
}

function ManagedSnsFields({
  draft,
  onDraftChange,
  disabled,
}: ProviderFieldsProps) {
  const workspaceId = useWorkspaceId()
  const { data: settings } = useManagedSnsSettings(workspaceId)
  const regions = settings?.allowed_regions ?? []
  return (
    <>
      <ManagedSnsBucketFields
        bucket={draft.bucket ?? ""}
        awsAccountId={draft.awsAccountId ?? ""}
        disabled={disabled}
        onChange={(next) => onDraftChange({ ...draft, ...next })}
      />
      <Select
        value={draft.region ?? ""}
        onValueChange={(next) => onDraftChange({ ...draft, region: next })}
        disabled={disabled}
      >
        <SelectTrigger className="font-mono text-xs" aria-label="AWS region">
          <SelectValue placeholder="The bucket's AWS region" />
        </SelectTrigger>
        <SelectContent>
          {regions.map((option) => (
            <SelectItem
              key={option}
              value={option}
              className="font-mono text-xs"
            >
              {option}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <p className="text-xs text-muted-foreground">
        Tracecat creates an SNS topic in the bucket's region that only this
        bucket in this account can publish to. The region can't change later.
        Afterwards, the bucket's owner points the bucket's event notifications
        at the topic.
      </p>
    </>
  )
}

/** The S3 notification config that sends new objects to `topicArn`. */
function bucketNotificationCommand(bucket: string, topicArn: string): string {
  const notification = JSON.stringify({
    TopicConfigurations: [
      { TopicArn: topicArn, Events: ["s3:ObjectCreated:*"] },
    ],
  })
  return `aws s3api put-bucket-notification-configuration --bucket ${shellQuote(bucket)} --notification-configuration ${shellQuote(notification)}`
}

/** The bucket and account of a managed source: shown, and changed with trigger:update. */
function ManagedSnsSettingsForm({ workspaceId, source }: ProviderSetupProps) {
  const canUpdate = useScopeCheck("trigger:update")
  const { updateEventSource } = useTriggerMutations(workspaceId)
  const saved = source.config.kind === "aws_sns_managed" ? source.config : null
  const [bucket, setBucket] = useState(saved?.bucket ?? "")
  const [awsAccountId, setAwsAccountId] = useState(saved?.aws_account_id ?? "")
  if (!saved) {
    return null
  }
  const changed =
    bucket.trim() !== saved.bucket ||
    awsAccountId.trim() !== saved.aws_account_id
  const failed = source.provisioning_status === "failed"
  const isDeleting = source.provisioning_status === "deleting"

  async function save(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!saved) {
      return
    }
    const accountId = awsAccountId.trim()
    if (!AWS_ACCOUNT_ID_RE.test(accountId)) {
      toast({
        title: "Couldn't save the source",
        description: "The AWS account ID is 12 digits.",
        variant: "destructive",
      })
      return
    }
    try {
      const updated = await updateEventSource.mutateAsync({
        sourceId: source.id,
        requestBody: {
          config: {
            kind: "aws_sns_managed",
            bucket: bucket.trim(),
            aws_account_id: accountId,
            region: saved.region,
          },
        },
      })
      // The API saves an ARN as the bucket name, which may equal the old one.
      if (updated.config.kind === "aws_sns_managed") {
        setBucket(updated.config.bucket)
        setAwsAccountId(updated.config.aws_account_id)
      }
    } catch (err) {
      toast({
        title: changed ? "Couldn't save the source" : "Couldn't retry",
        description: describeTriggerError(err),
        variant: "destructive",
      })
    }
  }

  if (canUpdate !== true) {
    return (
      <div className="space-y-1">
        <p className="text-xs font-medium">Bucket</p>
        <p className="font-mono text-xs text-muted-foreground">
          {saved.bucket} · account {saved.aws_account_id} · {saved.region}
        </p>
      </div>
    )
  }

  return (
    <form className="space-y-2" onSubmit={save}>
      <p className="text-xs font-medium">Bucket</p>
      <ManagedSnsBucketFields
        bucket={bucket}
        awsAccountId={awsAccountId}
        disabled={updateEventSource.isPending || isDeleting}
        onChange={(next) => {
          setBucket(next.bucket)
          setAwsAccountId(next.awsAccountId)
        }}
      />
      <Input
        aria-label="AWS region"
        className="font-mono text-xs"
        value={saved.region}
        disabled
        readOnly
      />
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          The region can't change. Create a new source for a bucket in another
          region.
        </p>
        <Button
          type="submit"
          size="sm"
          variant="outline"
          disabled={
            (!changed && !failed) || updateEventSource.isPending || isDeleting
          }
        >
          {!changed && failed ? "Retry" : "Save"}
        </Button>
      </div>
    </form>
  )
}

function ManagedSnsSetup({ workspaceId, source }: ProviderSetupProps) {
  if (source.config.kind !== "aws_sns_managed") {
    return null
  }
  const { bucket, topic_arn: topicArn } = source.config
  const status = source.provisioning_status ?? "pending"
  const ready = status === "ready" && Boolean(topicArn)

  let topic: React.ReactNode
  if (ready && topicArn) {
    topic = <CopyableValue value={topicArn} toastMessage="Topic ARN copied" />
  } else if (status === "failed") {
    topic = (
      <p className="text-xs text-muted-foreground">
        Tracecat couldn't finish setting up the topic. Fix the bucket or account
        ID and save, or retry.
      </p>
    )
  } else if (status === "deleting") {
    topic = (
      <p className="text-xs text-muted-foreground">
        Tracecat is deleting this source's topic.
      </p>
    )
  } else {
    topic = (
      <p className="text-xs text-muted-foreground">
        Tracecat is creating the topic. Its ARN shows here once it is ready,
        usually within a minute.
      </p>
    )
  }

  return (
    <div className="space-y-6">
      <ManagedSnsSettingsForm
        // Remount on another source or a new saved value, so the fields
        // start from what is saved.
        key={`${source.id}:${bucket}:${source.config.aws_account_id}`}
        workspaceId={workspaceId}
        source={source}
      />
      <div className="space-y-2">
        <p className="text-xs font-medium">SNS topic ARN</p>
        {topic}
      </div>
      {ready && topicArn ? (
        <div className="space-y-2">
          <p className="text-xs font-medium">Connect the bucket</p>
          <p className="text-xs text-muted-foreground">
            One step, done by the bucket's owner in their AWS account: send the
            bucket's object created events to the topic above. Tracecat can't
            make this change for you.
          </p>
          <ol className="list-decimal space-y-1.5 pl-4 text-xs text-muted-foreground">
            <li>
              In the S3 console, open the bucket, then Properties, then Event
              notifications, then Create event notification.
            </li>
            <li>Under Event types, choose All object create events.</li>
            <li>
              Under Destination, choose SNS topic, then Enter SNS topic ARN, and
              paste the ARN above.
            </li>
          </ol>
          <p className="text-xs text-muted-foreground">
            Or with the AWS CLI. This command replaces the bucket's whole
            notification configuration: if the bucket already has notifications,
            add this topic to them instead.
          </p>
          <CopyableValue
            value={bucketNotificationCommand(bucket, topicArn)}
            toastMessage="Command copied"
          />
        </div>
      ) : null}
      <p className="text-xs text-muted-foreground">
        While the source is offline, Tracecat ignores the bucket's uploads. They
        aren't queued or delivered later.
      </p>
    </div>
  )
}

/**
 * Every storage provider the object storage trigger can read, by event source
 * kind. Adding a provider is one entry here plus its fields and setup steps.
 */
export const EVENT_SOURCE_PROVIDERS: Partial<
  Record<EventSourceKind, EventSourceProviderDefinition>
> = {
  aws_sns: {
    kind: "aws_sns",
    label: "Amazon S3 (via SNS)",
    emptyDraft: { topicArn: "", bucket: "" },
    Fields: SnsFields,
    buildConfig: (draft) => {
      const topicArn = (draft.topicArn ?? "").trim()
      if (!topicArn) {
        return "Enter the SNS topic ARN."
      }
      const bucket = (draft.bucket ?? "").trim()
      // The API checks the bucket and saves an ARN as its name.
      return bucket
        ? { kind: "aws_sns", topic_arn: topicArn, bucket }
        : { kind: "aws_sns", topic_arn: topicArn }
    },
    describeSource: (source) =>
      source.config.kind === "aws_sns"
        ? source.config.topic_arn
        : (source.config.topic_arn ?? source.config.bucket),
    sender: "SNS",
    Setup: SnsSetup,
  },
  aws_sns_managed: {
    kind: "aws_sns_managed",
    label: "Amazon S3 (Tracecat-managed SNS topic)",
    emptyDraft: { bucket: "", awsAccountId: "", region: "" },
    Fields: ManagedSnsFields,
    buildConfig: (draft) => {
      const bucket = (draft.bucket ?? "").trim()
      if (!bucket) {
        return "Enter the S3 bucket."
      }
      const awsAccountId = (draft.awsAccountId ?? "").trim()
      if (!AWS_ACCOUNT_ID_RE.test(awsAccountId)) {
        return "Enter the 12-digit AWS account ID that owns the bucket."
      }
      const region = draft.region ?? ""
      if (!region) {
        return "Choose the bucket's AWS region."
      }
      // The API checks the bucket and saves an ARN as its name.
      return {
        kind: "aws_sns_managed",
        bucket,
        aws_account_id: awsAccountId,
        region,
      }
    },
    describeSource: (source) =>
      source.config.kind === "aws_sns_managed"
        ? `${source.config.bucket} · ${source.config.region}`
        : source.kind,
    sender: null,
    deleteNote: "Tracecat also deletes the source's SNS topic.",
    Setup: ManagedSnsSetup,
  },
}

/** Providers in picker order. */
export const EVENT_SOURCE_PROVIDER_LIST: EventSourceProviderDefinition[] =
  Object.values(EVENT_SOURCE_PROVIDERS).filter(
    (provider): provider is EventSourceProviderDefinition =>
      provider !== undefined
  )

/**
 * The provider of a source's kind, or `undefined` for a kind this build does
 * not know (a newer API). Callers show the raw kind name then.
 */
export function getEventSourceProvider(
  kind: string
): EventSourceProviderDefinition | undefined {
  // Own keys only: an unknown kind like "toString" must not hit the prototype.
  if (!Object.prototype.hasOwnProperty.call(EVENT_SOURCE_PROVIDERS, kind)) {
    return undefined
  }
  return EVENT_SOURCE_PROVIDERS[kind as EventSourceKind]
}

/** Where a source's events come from, or its raw kind for an unknown kind. */
export function describeEventSource(source: EventSourceRead): string {
  return (
    getEventSourceProvider(source.kind)?.describeSource(source) ?? source.kind
  )
}

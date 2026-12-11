/** @jest-environment node */

import { NextRequest } from "next/server"
import { GET as oauthCallback } from "@/app/auth/oauth/callback/route"
import { POST as samlCallback } from "@/app/auth/saml/acs/route"

const ORIGINAL_SERVICE_KEY = process.env.TRACECAT__SERVICE_KEY
const ATTRIBUTION_HEADERS = {
  "user-agent": "SyntheticBrowser/1.0",
  "x-forwarded-for": "198.51.100.20",
}

function infoResponse(): Response {
  return Response.json({ public_app_url: "http://localhost" })
}

function authResponse(): Response {
  return new Response(null, {
    headers: { "set-cookie": "session=synthetic; Path=/" },
  })
}

afterEach(() => {
  jest.restoreAllMocks()
  if (ORIGINAL_SERVICE_KEY === undefined) {
    delete process.env.TRACECAT__SERVICE_KEY
  } else {
    process.env.TRACECAT__SERVICE_KEY = ORIGINAL_SERVICE_KEY
  }
})

describe("authentication callback attribution", () => {
  it("forwards OAuth attribution and cookies to the backend", async () => {
    const fetchMock = jest
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(authResponse())
      .mockResolvedValueOnce(infoResponse())
    const request = new NextRequest(
      "http://localhost/auth/oauth/callback?code=synthetic",
      {
        headers: {
          ...ATTRIBUTION_HEADERS,
          cookie: "session=synthetic",
        },
      }
    )

    await oauthCallback(request)

    const headers = new Headers(fetchMock.mock.calls[0][1]?.headers)
    expect(headers.get("cookie")).toBe("session=synthetic")
    expect(headers.get("user-agent")).toBe("SyntheticBrowser/1.0")
    expect(headers.get("x-forwarded-for")).toBe("198.51.100.20")
  })

  it("forwards SAML attribution without requiring TRACECAT__SERVICE_KEY or sending service headers", async () => {
    delete process.env.TRACECAT__SERVICE_KEY
    const fetchMock = jest
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(infoResponse())
      .mockResolvedValueOnce(authResponse())
    const formData = new FormData()
    formData.set("SAMLResponse", "synthetic-response")
    formData.set("RelayState", "synthetic-relay-state")
    const request = new NextRequest("http://localhost/auth/saml/acs", {
      method: "POST",
      body: formData,
      headers: ATTRIBUTION_HEADERS,
    })

    const response = await samlCallback(request)

    expect(response.status).toBe(303)
    const fetchInit = fetchMock.mock.calls[1][1]
    const body = fetchInit?.body
    expect(body).toBeInstanceOf(FormData)
    if (body instanceof FormData) {
      expect(body.get("SAMLResponse")).toBe("synthetic-response")
      expect(body.get("RelayState")).toBe("synthetic-relay-state")
    }
    const headers = new Headers(fetchInit?.headers)
    expect(headers.get("user-agent")).toBe("SyntheticBrowser/1.0")
    expect(headers.get("x-forwarded-for")).toBe("198.51.100.20")
    expect(headers.get("x-tracecat-role-type")).toBeNull()
    expect(headers.get("x-tracecat-role-service-id")).toBeNull()
    expect(headers.get("x-tracecat-service-key")).toBeNull()
  })

  it("omits service headers on SAML ACS even when TRACECAT__SERVICE_KEY is set", async () => {
    process.env.TRACECAT__SERVICE_KEY = "synthetic-service-key"
    const fetchMock = jest
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(infoResponse())
      .mockResolvedValueOnce(authResponse())
    const formData = new FormData()
    formData.set("SAMLResponse", "synthetic-response")
    const request = new NextRequest("http://localhost/auth/saml/acs", {
      method: "POST",
      body: formData,
      headers: ATTRIBUTION_HEADERS,
    })

    await samlCallback(request)

    const headers = new Headers(fetchMock.mock.calls[1][1]?.headers)
    expect(headers.get("x-tracecat-role-type")).toBeNull()
    expect(headers.get("x-tracecat-role-service-id")).toBeNull()
    expect(headers.get("x-tracecat-service-key")).toBeNull()
  })
})

describe("OAuth callback failures", () => {
  function forbiddenResponse(detail: unknown): Response {
    return Response.json({ detail }, { status: 403 })
  }

  async function redirectLocation(detail: unknown): Promise<string | null> {
    jest
      .spyOn(global, "fetch")
      .mockResolvedValueOnce(forbiddenResponse(detail))
      .mockResolvedValueOnce(infoResponse())
    jest.spyOn(console, "error").mockImplementation(() => {})
    const request = new NextRequest(
      "http://localhost/auth/oauth/callback?code=synthetic"
    )
    const response = await oauthCallback(request)
    return response.headers.get("location")
  }

  it("carries the SAML enforcement code to the error page", async () => {
    await expect(
      redirectLocation({ code: "saml_enforced", message: "synthetic" })
    ).resolves.toBe("http://localhost/auth/error?code=saml_enforced")
  })

  it.each([
    "SAML authentication is enforced for this organization",
    { code: "unknown_code" },
  ])("falls back to the generic error page for %p", async (detail) => {
    await expect(redirectLocation(detail)).resolves.toBe(
      "http://localhost/auth/error"
    )
  })
})

"use client"

import { AlertTriangleIcon } from "lucide-react"
import { useFormContext, useWatch } from "react-hook-form"
import type {
  OAuthConnectionRef,
  RegistryOAuthSecret,
  RegistrySecretType,
} from "@/client"
import { ControlFlowField } from "@/components/builder/panel/control-flow-fields"
import {
  FormControl,
  FormField,
  FormItem,
  FormMessage,
} from "@/components/ui/form"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useIntegrations } from "@/lib/hooks"
import { findProviderForIntegration } from "@/lib/integrations"
import { useWorkspaceId } from "@/providers/workspace-id"

const AUTO_VALUE = "__auto__"

const GRANT_LABELS: Record<OAuthConnectionRef["grant_type"], string> = {
  authorization_code: "Delegated access",
  client_credentials: "Client credentials",
}

// Microsoft Graph templates filter tokens by `auth_mode` after the pick; `auto` accepts either.
const AUTH_MODE_GRANTS: Record<string, OAuthConnectionRef["grant_type"]> = {
  application: "client_credentials",
  delegated: "authorization_code",
}

const AUTH_MODE_FOR_GRANT: Record<OAuthConnectionRef["grant_type"], string> = {
  authorization_code: "delegated",
  client_credentials: "application",
}

type OAuthConnectionForm = { oauth_connection?: OAuthConnectionRef }

function connectionKey(connection: OAuthConnectionRef): string {
  return `${connection.provider_id}:${connection.grant_type}`
}

function sameConnection(a: OAuthConnectionRef, b: OAuthConnectionRef) {
  return a.provider_id === b.provider_id && a.grant_type === b.grant_type
}

/**
 * The action's effective `auth_mode`: the set input, else the template default.
 * Undefined when the action has no `auth_mode` input.
 */
export function resolveAuthMode(
  properties: Record<string, unknown>,
  inputs: Record<string, unknown>
): unknown {
  const property = properties.auth_mode
  if (typeof property !== "object" || property === null) {
    return undefined
  }
  return inputs.auth_mode ?? (property as { default?: unknown }).default
}

/**
 * Warning when the action's `auth_mode` excludes the picked grant, else null.
 * Expressions and `auto` never conflict.
 */
export function authModeConflict(
  authMode: unknown,
  pick: OAuthConnectionRef | undefined
): string | null {
  const grant =
    typeof authMode === "string" ? AUTH_MODE_GRANTS[authMode] : undefined
  if (!pick || !grant || grant === pick.grant_type) {
    return null
  }
  return `auth_mode is ${authMode}, which only uses ${GRANT_LABELS[grant]} tokens. Set auth_mode to ${AUTH_MODE_FOR_GRANT[pick.grant_type]} or auto, or this action will fail.`
}

/**
 * Action panel field for the preferred OAuth connection. Shown when the action
 * declares more than one OAuth connection, or a preference is already saved.
 */
export function OAuthConnectionField({
  secrets,
  authMode,
}: {
  secrets: RegistrySecretType[]
  authMode?: unknown
}) {
  const { control } = useFormContext<OAuthConnectionForm>()
  const value = useWatch({ control, name: "oauth_connection" })
  const oauthSecrets = secrets.filter(
    (secret): secret is RegistryOAuthSecret => secret.type === "oauth"
  )
  if (oauthSecrets.length < 2 && !value) {
    return null
  }
  const conflict = authModeConflict(authMode, value)
  return (
    <ControlFlowField
      label="OAuth connection"
      description="Prefer this connection. Falls back to the default order if it isn't connected."
    >
      <FormField
        name="oauth_connection"
        control={control}
        render={({ field }) => (
          <FormItem>
            <FormMessage className="whitespace-pre-line" />
            <FormControl>
              <OAuthConnectionSelect
                oauthSecrets={oauthSecrets}
                value={field.value}
                onChange={field.onChange}
              />
            </FormControl>
            {conflict && (
              <p className="flex items-start gap-1 text-xs text-amber-600 dark:text-amber-400">
                <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
                {conflict}
              </p>
            )}
          </FormItem>
        )}
      />
    </ControlFlowField>
  )
}

/**
 * Picks which of an action's declared OAuth connections to prefer. A saved
 * pick stays selectable even when it is not connected or not declared.
 */
function OAuthConnectionSelect({
  oauthSecrets,
  value,
  onChange,
}: {
  oauthSecrets: RegistryOAuthSecret[]
  value: OAuthConnectionRef | undefined
  onChange: (value: OAuthConnectionRef | undefined) => void
}) {
  const workspaceId = useWorkspaceId()
  const { integrations, providers } = useIntegrations(workspaceId)

  const declared: OAuthConnectionRef[] = oauthSecrets.map((secret) => ({
    provider_id: secret.provider_id,
    grant_type: secret.grant_type,
  }))
  const options = [...declared]
  if (value && !declared.some((option) => sameConnection(option, value))) {
    options.push(value)
  }

  function baseLabel(connection: OAuthConnectionRef): string {
    return (
      findProviderForIntegration(providers, connection)?.name ??
      connection.provider_id
    )
  }

  // Grant variants of one provider can share a name; disambiguate only then.
  function label(connection: OAuthConnectionRef): string {
    const name = baseLabel(connection)
    const shared = options.some(
      (other) => !sameConnection(other, connection) && baseLabel(other) === name
    )
    return shared ? `${name} (${GRANT_LABELS[connection.grant_type]})` : name
  }

  function status(connection: OAuthConnectionRef): string | null {
    if (!declared.some((option) => sameConnection(option, connection))) {
      return "Not used by this action"
    }
    if (integrations === undefined) {
      return null
    }
    const connected = integrations.some(
      (integration) =>
        sameConnection(integration, connection) &&
        integration.status === "connected"
    )
    return connected ? null : "Not connected"
  }

  return (
    <Select
      value={value ? connectionKey(value) : AUTO_VALUE}
      onValueChange={(next) =>
        onChange(options.find((option) => connectionKey(option) === next))
      }
    >
      <SelectTrigger className="h-8 text-xs">
        <SelectValue placeholder="Auto (default order)" />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={AUTO_VALUE} className="text-xs">
          Auto (default order)
        </SelectItem>
        {options.map((option) => {
          const optionStatus = status(option)
          return (
            <SelectItem
              key={connectionKey(option)}
              value={connectionKey(option)}
              className="text-xs"
            >
              {label(option)}
              {optionStatus && (
                <span className="ml-2 text-muted-foreground">
                  {optionStatus}
                </span>
              )}
            </SelectItem>
          )
        })}
      </SelectContent>
    </Select>
  )
}

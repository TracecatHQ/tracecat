"use client"

import { Switch } from "@/components/ui/switch"
import {
  useNotificationPreferences,
  useSetNotificationPreference,
} from "@/hooks/use-notifications"

/** Readable names for notification types; unknown types show their key. */
const TYPE_LABELS: Record<string, { label: string; description: string }> = {
  message: {
    label: "Messages",
    description: "Notifications sent by people, agents and workflows.",
  },
  "case.user_mentioned": {
    label: "Case mentions",
    description: "Someone mentions you in a case comment.",
  },
}

/** The user's on/off switch for each notification type, in the settings modal. */
export function NotificationSettings() {
  const { data: preferences, isLoading } = useNotificationPreferences()
  const { mutate: setPreference, isPending } = useSetNotificationPreference()

  return (
    <div className="space-y-6">
      <div className="space-y-1">
        <h2 className="text-sm font-medium">Notifications</h2>
        <p className="text-sm text-muted-foreground">
          Choose which notifications appear in your inbox. These settings apply
          in every workspace.
        </p>
      </div>
      {isLoading ? null : (
        <div className="divide-y rounded-lg border">
          {(preferences ?? []).map((preference) => {
            const text = TYPE_LABELS[preference.type]
            const switchId = `notification-preference-${preference.type}`
            return (
              <div
                key={preference.type}
                className="flex items-center justify-between gap-4 p-4"
              >
                <div className="space-y-0.5">
                  <label htmlFor={switchId} className="text-sm font-medium">
                    {text?.label ?? preference.type}
                  </label>
                  {text && (
                    <p className="text-sm text-muted-foreground">
                      {text.description}
                    </p>
                  )}
                </div>
                <Switch
                  id={switchId}
                  checked={preference.enabled}
                  disabled={isPending}
                  onCheckedChange={(enabled) =>
                    setPreference({ type: preference.type, enabled })
                  }
                />
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

"use client"

import { OrgAgentWorkspaceAccess } from "@/components/organization/org-agent-workspace-access"
import { OrgSettingsAgentForm } from "@/components/organization/org-settings-agent"
import { SettingsPage } from "@/components/settings/settings-layout"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

const TAB_TRIGGER_CLASS =
  "rounded-none border-b-2 border-transparent px-4 py-2.5 data-[state=active]:border-primary data-[state=active]:bg-transparent data-[state=active]:shadow-none"

export default function AgentSettingsPage() {
  return (
    <SettingsPage title="Configuration" width="wide">
      <Tabs defaultValue="providers" className="w-full">
        <TabsList className="inline-flex h-auto w-auto justify-start gap-0 rounded-none border-b border-border/30 bg-transparent p-0">
          <TabsTrigger value="providers" className={TAB_TRIGGER_CLASS}>
            Providers &amp; keys
          </TabsTrigger>
          <TabsTrigger value="workspaces" className={TAB_TRIGGER_CLASS}>
            Workspace access
          </TabsTrigger>
        </TabsList>
        <TabsContent value="providers" className="mt-6 space-y-8">
          <OrgSettingsAgentForm />
        </TabsContent>
        <TabsContent value="workspaces" className="mt-6">
          <OrgAgentWorkspaceAccess />
        </TabsContent>
      </Tabs>
    </SettingsPage>
  )
}

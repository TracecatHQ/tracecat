"use client"

import { OrgAgentWorkspaceAccess } from "@/components/organization/org-agent-workspace-access"
import { OrgSettingsAgentForm } from "@/components/organization/org-settings-agent"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

const TAB_TRIGGER_CLASS =
  "rounded-none border-b-2 border-transparent px-4 py-2.5 data-[state=active]:border-primary data-[state=active]:bg-transparent data-[state=active]:shadow-none"

export default function AgentSettingsPage() {
  return (
    <div className="size-full overflow-auto">
      <div className="container flex h-full max-w-[1000px] flex-col space-y-12">
        <div className="flex w-full">
          <div className="items-start space-y-3 text-left">
            <h2 className="text-2xl font-semibold tracking-tight">
              Configuration
            </h2>
            <p className="text-base text-muted-foreground">
              Configure AI models and credentials for your organization's agent
              operations.
            </p>
          </div>
        </div>

        <Tabs defaultValue="providers" className="w-full">
          <TabsList className="inline-flex h-auto w-auto justify-start gap-0 rounded-none border-b border-border/30 bg-transparent p-0">
            <TabsTrigger value="providers" className={TAB_TRIGGER_CLASS}>
              Providers &amp; keys
            </TabsTrigger>
            <TabsTrigger value="workspaces" className={TAB_TRIGGER_CLASS}>
              Workspace access
            </TabsTrigger>
          </TabsList>
          <TabsContent value="providers" className="mt-6">
            <OrgSettingsAgentForm />
          </TabsContent>
          <TabsContent value="workspaces" className="mt-6">
            <OrgAgentWorkspaceAccess />
          </TabsContent>
        </Tabs>
      </div>
    </div>
  )
}

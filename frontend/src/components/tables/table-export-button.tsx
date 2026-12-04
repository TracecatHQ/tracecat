"use client"

import { DownloadIcon, Loader2 } from "lucide-react"
import { useParams } from "next/navigation"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import { toast } from "@/components/ui/use-toast"
import { client } from "@/lib/api"
import { downloadBlob } from "@/lib/download"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Downloads the current table as a CSV file. */
export function TableExportButton() {
  const params = useParams<{ tableId?: string }>()
  const tableId = params?.tableId
  const workspaceId = useWorkspaceId()
  const [isExporting, setIsExporting] = useState(false)

  async function handleExport() {
    if (!tableId) {
      return
    }
    setIsExporting(true)
    try {
      const response = await client.get<Blob>(`/tables/${tableId}/csv`, {
        params: { workspace_id: workspaceId },
        responseType: "blob",
      })
      const disposition = String(response.headers["content-disposition"] ?? "")
      const filename =
        disposition.match(/filename="?([^"]+)"?/)?.[1] ?? `${tableId}.csv`
      downloadBlob(response.data, filename)
    } catch (error) {
      console.error("Failed to export table", error)
      toast({
        title: "Failed to export table",
        description: "Could not download the CSV file. Please try again.",
      })
    } finally {
      setIsExporting(false)
    }
  }

  return (
    <Button
      variant="outline"
      size="sm"
      className="h-7 bg-background"
      disabled={!tableId || isExporting}
      onClick={handleExport}
    >
      {isExporting ? (
        <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
      ) : (
        <DownloadIcon className="mr-1 h-3.5 w-3.5" />
      )}
      Export
    </Button>
  )
}

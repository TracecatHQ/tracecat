"use client"

import { useState } from "react"
import { toast } from "@/components/ui/use-toast"
import { client } from "@/lib/api"
import { downloadBlob } from "@/lib/download"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Downloads a table as a CSV file from `GET /tables/{table_id}/csv`. */
export function useTableCsvExport(tableId: string | undefined) {
  const workspaceId = useWorkspaceId()
  const [isExporting, setIsExporting] = useState(false)

  async function exportCsv() {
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

  return { exportCsv, isExporting }
}

"use client"

import {
  type CaseExportJobCreate,
  type CaseExportJobRead,
  type CaseImportJobCreate,
  type CaseImportJobRead,
  casesCreateCaseExportJob,
  casesCreateCaseImportJob,
  casesCreateCaseImportUpload,
  casesGetCaseExportDownload,
  casesListCaseExportJobs,
  casesListCaseImportJobs,
  casesUndoCaseImportJob,
  type TransferStatus,
} from "@/client"
import { retryHandler, type TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

const JOBS_PAGE_SIZE = 20
const POLL_MS = 2_000
const ACTIVE_STATUSES: readonly TransferStatus[] = [
  "queued",
  "running",
  "undoing",
]

/** Whether a case export or import job is still being worked on. */
export function isTransferActive(status: TransferStatus): boolean {
  return ACTIVE_STATUSES.includes(status)
}

function exportJobsKey(workspaceId: string) {
  return ["case-export-jobs", workspaceId] as const
}

function importJobsKey(workspaceId: string) {
  return ["case-import-jobs", workspaceId] as const
}

function pollWhileActive(jobs: { status: TransferStatus }[] | undefined) {
  return jobs?.some((job) => isTransferActive(job.status)) ? POLL_MS : false
}

/**
 * The workspace's most recent case export jobs, polled while one is running.
 *
 * @param enabled - Gate the request on `case:export` and the plan.
 */
export function useCaseExportJobs(workspaceId: string, enabled = true) {
  const queryClient = useQueryClient()
  const { data, isLoading, error } = useQuery<
    CaseExportJobRead[],
    TracecatApiError
  >({
    queryKey: exportJobsKey(workspaceId),
    queryFn: async () =>
      (await casesListCaseExportJobs({ workspaceId, limit: JOBS_PAGE_SIZE }))
        .items,
    enabled: enabled && Boolean(workspaceId),
    retry: retryHandler,
    refetchInterval: (query) => pollWhileActive(query.state.data),
  })
  const { mutateAsync: createExport, isPending: createExportPending } =
    useMutation<CaseExportJobRead, TracecatApiError, CaseExportJobCreate>({
      mutationFn: (requestBody) =>
        casesCreateCaseExportJob({ workspaceId, requestBody }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: exportJobsKey(workspaceId) }),
    })
  const { mutateAsync: getDownload } = useMutation({
    mutationFn: (jobId: string) =>
      casesGetCaseExportDownload({ workspaceId, jobId }),
  })
  return {
    exportJobs: data,
    exportJobsLoading: isLoading,
    exportJobsError: error,
    createExport,
    createExportPending,
    getDownload,
  }
}

/**
 * The workspace's most recent case import jobs, polled while one is running.
 *
 * @param enabled - Gate the request on `case:import` and the plan.
 */
export function useCaseImportJobs(workspaceId: string, enabled = true) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: importJobsKey(workspaceId) })
  const { data, isLoading, error } = useQuery<
    CaseImportJobRead[],
    TracecatApiError
  >({
    queryKey: importJobsKey(workspaceId),
    queryFn: async () =>
      (await casesListCaseImportJobs({ workspaceId, limit: JOBS_PAGE_SIZE }))
        .items,
    enabled: enabled && Boolean(workspaceId),
    retry: retryHandler,
    refetchInterval: (query) => pollWhileActive(query.state.data),
  })
  const { mutateAsync: uploadBundle, isPending: uploadPending } = useMutation({
    mutationFn: async (file: File) => {
      const upload = await casesCreateCaseImportUpload({ workspaceId })
      if (file.size > upload.max_bytes) {
        throw new Error("The bundle is larger than the import limit")
      }
      // The bundle goes straight to object storage, not through the API.
      const response = await fetch(upload.upload_url, {
        method: upload.method ?? "PUT",
        headers: upload.headers,
        body: file,
      })
      if (!response.ok) {
        throw new Error(`Upload failed with ${response.status}`)
      }
      return upload
    },
  })
  const { mutateAsync: createImport, isPending: createImportPending } =
    useMutation<CaseImportJobRead, TracecatApiError, CaseImportJobCreate>({
      mutationFn: (requestBody) =>
        casesCreateCaseImportJob({ workspaceId, requestBody }),
      onSuccess: invalidate,
    })
  const { mutateAsync: undoImport, isPending: undoPending } = useMutation<
    CaseImportJobRead,
    TracecatApiError,
    string
  >({
    mutationFn: (jobId) => casesUndoCaseImportJob({ workspaceId, jobId }),
    onSuccess: invalidate,
  })
  return {
    importJobs: data,
    importJobsLoading: isLoading,
    importJobsError: error,
    uploadBundle,
    uploadPending,
    createImport,
    createImportPending,
    undoImport,
    undoPending,
  }
}

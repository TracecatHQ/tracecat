import Link from "next/link"
import { Fragment, type ReactNode } from "react"
import { CrumbSeparator } from "@/components/nav/scope-breadcrumb"
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
} from "@/components/ui/breadcrumb"

export function normalizeFolderPath(folderPath: string | null | undefined) {
  if (!folderPath || folderPath === "/") return "/"
  const pathWithLeadingSlash = folderPath.startsWith("/")
    ? folderPath
    : `/${folderPath}`
  return pathWithLeadingSlash.endsWith("/") && pathWithLeadingSlash !== "/"
    ? pathWithLeadingSlash.slice(0, -1)
    : pathWithLeadingSlash
}

export function getFolderPathHref(baseHref: string, folderPath: string) {
  if (folderPath === "/") return `${baseHref}?view=folders&path=%2F`
  return `${baseHref}?view=folders&path=${encodeURIComponent(folderPath)}`
}

export function FolderPathBreadcrumb({
  rootLabel,
  rootHref,
  folderPath,
  currentPage,
  currentPageFallback,
}: {
  rootLabel: ReactNode
  rootHref: string
  folderPath?: string | null
  currentPage?: ReactNode
  currentPageFallback?: ReactNode
}) {
  const normalizedPath = normalizeFolderPath(folderPath)
  const segments = normalizedPath.split("/").filter(Boolean)
  const hasCurrentPage =
    currentPage !== undefined || currentPageFallback !== undefined

  return (
    <Breadcrumb>
      <BreadcrumbList className="relative z-10 flex items-center gap-1.5 text-xs flex-nowrap overflow-hidden whitespace-nowrap min-w-0 bg-transparent pr-1">
        <BreadcrumbItem>
          <BreadcrumbLink asChild className="font-medium hover:no-underline">
            <Link href={rootHref}>{rootLabel}</Link>
          </BreadcrumbLink>
        </BreadcrumbItem>
        {segments.map((segment, index) => {
          const currentFolderPath = `/${segments.slice(0, index + 1).join("/")}`
          const isLastFolder = index === segments.length - 1
          const shouldRenderAsPage = isLastFolder && !hasCurrentPage
          return (
            <Fragment key={currentFolderPath}>
              <CrumbSeparator />
              <BreadcrumbItem>
                {shouldRenderAsPage ? (
                  <BreadcrumbPage className="font-medium text-muted-foreground">
                    {segment}
                  </BreadcrumbPage>
                ) : (
                  <BreadcrumbLink
                    asChild
                    className="font-medium hover:no-underline"
                  >
                    <Link href={getFolderPathHref(rootHref, currentFolderPath)}>
                      {segment}
                    </Link>
                  </BreadcrumbLink>
                )}
              </BreadcrumbItem>
            </Fragment>
          )
        })}
        {hasCurrentPage ? (
          <>
            <CrumbSeparator />
            <BreadcrumbItem>
              {currentPage !== undefined && currentPage !== null ? (
                <BreadcrumbPage className="min-w-0 font-medium text-muted-foreground">
                  {currentPage}
                </BreadcrumbPage>
              ) : (
                currentPageFallback
              )}
            </BreadcrumbItem>
          </>
        ) : null}
      </BreadcrumbList>
    </Breadcrumb>
  )
}

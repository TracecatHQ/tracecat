import { notFound } from "next/navigation"
import { SkillsStudio } from "@/components/skills/skills-studio"

const SKILL_ID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/**
 * Workspace skill detail page.
 *
 * @returns The skills studio editor for the requested skill.
 */
export default async function SkillDetailPage({
  params,
}: {
  params: Promise<{ skillId: string }>
}) {
  const { skillId } = await params
  if (!SKILL_ID_RE.test(skillId)) {
    notFound()
  }
  return <SkillsStudio />
}

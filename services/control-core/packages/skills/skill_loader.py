"""Skill Loader — discovers, indexes, and matches skills.

Skills are directories containing a SKILL.md file with metadata
and instructions. Located under data_dir/skills/.

Based on Hermes Agent's skill system (agentskills.io standard).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_SKILL_DESCRIPTION = 120  # chars shown in system prompt index


@dataclass
class Skill:
    """A discovered skill."""
    name: str
    description: str
    path: Path
    content: str = ""  # full SKILL.md content
    keywords: list[str] = field(default_factory=list)
    category: str = "general"

    def to_index_entry(self) -> str:
        desc = self.description[:_MAX_SKILL_DESCRIPTION]
        return f"- {self.name}: {desc}"


class SkillLoader:
    """Discovers and manages skills from the filesystem."""

    def __init__(self, data_dir: str):
        self._skills_dir = Path(data_dir) / "skills"
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        self._skills: dict[str, Skill] = {}
        self._loaded = False

    def discover(self) -> dict[str, Skill]:
        """Scan skills directory (including category subdirectories) and parse all SKILL.md files."""
        if self._loaded:
            return self._skills

        self._skills.clear()
        # Scan recursively to support category/skill-name/SKILL.md structure
        for skill_md in self._skills_dir.rglob("SKILL.md"):
            skill_dir = skill_md.parent

            try:
                content = skill_md.read_text(encoding="utf-8")
                skill = self._parse_skill_md(skill_dir.name, skill_md, content)
                if skill:
                    self._skills[skill.name] = skill
            except Exception as e:
                logger.warning("Failed to parse skill %s: %s", skill_dir.name, e)

        self._loaded = True
        logger.info("Discovered %d skills: %s", len(self._skills), list(self._skills.keys()))
        return self._skills

    def _parse_skill_md(self, dirname: str, path: Path, content: str) -> Skill | None:
        """Parse SKILL.md frontmatter and body."""
        # Parse frontmatter (--- key: value ---)
        name = dirname.lower().replace("_", "-")
        description = ""
        category = "general"

        if content.startswith("---"):
            end = content.find("---", 3)
            if end > 0:
                frontmatter = content[3:end].strip()
                for line in frontmatter.split("\n"):
                    if line.startswith("name:"):
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("description:"):
                        description = line.split(":", 1)[1].strip().strip('"')
                    elif line.startswith("category:"):
                        category = line.split(":", 1)[1].strip()

        if not description:
            # Try to extract from first heading or paragraph
            lines = content.split("\n")
            for i, line in enumerate(lines):
                if line.startswith("# ") and i > 0:
                    description = line[2:].strip()
                    break
                elif not line.startswith("#") and not line.startswith("-") and line.strip() and i > 2:
                    description = line.strip()[:100]
                    break

        if not description:
            description = f"Skill: {name}"

        # Extract keywords from content (for matching)
        keywords = self._extract_keywords(content)

        return Skill(
            name=name,
            description=description,
            path=path,
            content=content,
            keywords=keywords,
            category=category,
        )

    def _extract_keywords(self, content: str) -> list[str]:
        """Extract keywords for matching user messages to skills."""
        keywords: list[str] = []

        # Common patterns
        patterns = [
            r"写|撰写|编写|创作|文章|报告|文档",
            r"分析|数据|统计|图表|图表",
            r"代码|审查|review|bug|优化",
            r"PPT|幻灯|演示|slides",
            r"翻译|translate|中英|润色",
            r"搜索|search|查找|检索",
            r"部署|deploy|安装|install",
            r"测试|test|验证",
        ]
        for p in patterns:
            if re.search(p, content, re.IGNORECASE):
                keywords.extend(re.findall(r"[\u4e00-\u9fa5]+|[a-z]+", p))

        return list(set(keywords))[:10]

    def match(self, message: str) -> Skill | None:
        """Find the best matching skill for a user message."""
        skills = self.discover()
        if not skills:
            return None

        msg_lower = message.lower()
        best_skill: Skill | None = None
        best_score = 0

        for skill in skills.values():
            score = 0
            # Check name match
            if skill.name.lower() in msg_lower:
                score += 10
            # Check keyword match
            for kw in skill.keywords:
                if kw.lower() in msg_lower:
                    score += 3
            # Check description words
            for word in skill.description.lower().split():
                if len(word) > 2 and word in msg_lower:
                    score += 1

            if score > best_score:
                best_score = score
                best_skill = skill

        # Require minimum score to avoid false positives
        return best_skill if best_score >= 3 else None

    def build_system_prompt_index(self) -> str:
        """Build a compact skill index for the system prompt."""
        skills = self.discover()
        if not skills:
            return ""

        entries = [s.to_index_entry() for s in skills.values()]
        return (
            "You have access to the following skills. "
            "If the user's request matches one, follow its instructions:\n"
            + "\n".join(entries)
        )

    def get_skill_content(self, name: str) -> str | None:
        """Get full SKILL.md content for a specific skill."""
        skills = self.discover()
        skill = skills.get(name)
        return skill.content if skill else None

    def create_skill(self, name: str, description: str, content: str) -> bool:
        """Create a new skill (from /learn or user creation)."""
        skill_dir = self.skills_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)

        skill_md = skill_dir / "SKILL.md"
        full_content = f"---\nname: {name}\ndescription: {description}\n---\n\n{content}"
        skill_md.write_text(full_content, encoding="utf-8")

        # Invalidate cache
        self._loaded = False
        return True

    def list_skills(self) -> list[dict]:
        """List all skills with metadata."""
        skills = self.discover()
        return [
            {
                "name": s.name,
                "description": s.description,
                "category": s.category,
                "path": str(s.path),
            }
            for s in skills.values()
        ]

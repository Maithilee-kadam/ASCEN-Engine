import json
import re
from dataclasses import dataclass, field
from typing import Optional
from app.agent.project_builder import (
    build_backend_prompt,
    build_frontend_prompt,
    build_project_plan_prompt,
    build_single_project_prompt,
    detect_project_stack,
)
from app.agent.tools import is_website_goal, requires_external_approval
from app.router.classifier import classify_capability, is_complex_request, is_full_project_goal


@dataclass
class PlannedStep:
    key: str
    title: str
    description: str
    capability: str = "chat"
    priority: int = 2
    depends_on: list[str] = field(default_factory=list)
    tool: Optional[str] = None
    requires_approval: bool = False


class TaskPlanner:
    """Decomposes user requests into structured DAG execution plans."""

    def build_deterministic_plan(
        self,
        prompt: str,
        has_images: bool = False,
        has_documents: bool = False,
        explicit_mode: str = "auto",
    ) -> list[PlannedStep]:
        capability = classify_capability(
            prompt,
            has_images=has_images,
            has_documents=has_documents,
            explicit_mode=explicit_mode,
        )

        # Single-step fast path for simple requests
        if not is_complex_request(prompt, explicit_mode=explicit_mode):
            return [
                PlannedStep(
                    key="step_1",
                    title=self._short_title(prompt, capability),
                    description=prompt,
                    capability=capability,
                    priority=1,
                    depends_on=[],
                )
            ]

        # Multi-step decomposition for complex requests
        clauses = self._split_clauses(prompt)
        if len(clauses) >= 2:
            steps: list[PlannedStep] = []
            for idx, clause in enumerate(clauses[:4], start=1):
                cap = classify_capability(clause, has_images=(has_images and idx == 1), has_documents=has_documents)
                steps.append(
                    PlannedStep(
                        key=f"step_{idx}",
                        title=self._short_title(clause, cap),
                        description=clause,
                        capability=cap,
                        priority=1 if idx == 1 else 2,
                        depends_on=[],
                    )
                )
            # Final synthesis step depends on all parallel research/subtask steps
            steps.append(
                PlannedStep(
                    key="synthesize",
                    title="Combine and refine final response",
                    description=(
                        "Synthesize the outputs from the preceding steps into a single clear, "
                        "well-structured final answer to the user's request:\n" + prompt
                    ),
                    capability="reasoning",
                    priority=1,
                    depends_on=[s.key for s in steps],
                )
            )
            return steps

        # Standard 3-stage plan: Analyze -> Execute (or parallel drafts) -> Synthesize
        return [
            PlannedStep(
                key="analyze",
                title="Analyze requirements and structure",
                description=f"Analyze the request, identify key requirements, constraints, and outline a thorough solution:\n{prompt}",
                capability="reasoning",
                priority=1,
                depends_on=[],
            ),
            PlannedStep(
                key="execute",
                title="Develop detailed solution",
                description=f"Using the analysis context, produce the complete solution for:\n{prompt}",
                capability=capability,
                priority=1,
                depends_on=["analyze"],
            ),
        ]

    def build_goal_plan(
        self,
        goal: str,
        *,
        generate_assets: bool = True,
    ) -> list[PlannedStep]:
        """Builds an executable autonomous DAG plan with real tools, verification,
        and approval gates for sensitive external actions.
        """
        cleaned = (goal or "").strip()
        needs_approval = requires_external_approval(cleaned)

        # Complete multi-file project generation workflow (dynamically adapts to ANY stack!)
        if is_full_project_goal(cleaned):
            stack = detect_project_stack(cleaned)
            if stack["is_fullstack"]:
                steps = [
                    PlannedStep(
                        key="plan_project",
                        title="Plan project architecture & API contract",
                        description=build_project_plan_prompt(cleaned, stack),
                        capability="reasoning",
                        priority=1,
                        depends_on=[],
                    ),
                    PlannedStep(
                        key="build_backend",
                        title=f"Generate {stack['backend']} backend files",
                        description=build_backend_prompt(cleaned, stack, ""),
                        capability="code",
                        priority=1,
                        depends_on=["plan_project"],
                    ),
                    PlannedStep(
                        key="build_frontend",
                        title=f"Generate {stack['frontend']} frontend files",
                        description=build_frontend_prompt(cleaned, stack, ""),
                        capability="code",
                        priority=1,
                        depends_on=["plan_project", "build_backend"],
                    ),
                    PlannedStep(
                        key="build_docs",
                        title="Generate README and setup guide",
                        description=(
                            f"Write a concise, complete README.md for: {cleaned}. "
                            "Include prerequisites, exact backend/frontend run commands, API endpoints table, "
                            "and project structure inside === FILE: README.md === with a ```markdown fenced block."
                        ),
                        capability="reasoning",
                        priority=2,
                        depends_on=["build_backend", "build_frontend"],
                    ),
                    PlannedStep(
                        key="save_verify_project",
                        title="Save, verify, and package project ZIP",
                        description="Validate structure, imports, dependencies, API alignment, CORS, and package project ZIP.",
                        capability="tool",
                        priority=1,
                        depends_on=["build_backend", "build_frontend", "build_docs"],
                        tool="save_verify_project",
                    ),
                ]
            else:
                steps = [
                    PlannedStep(
                        key="plan_project",
                        title="Plan project architecture & files",
                        description=build_project_plan_prompt(cleaned, stack),
                        capability="reasoning",
                        priority=1,
                        depends_on=[],
                    ),
                    PlannedStep(
                        key="build_project",
                        title="Generate complete project files",
                        description=build_single_project_prompt(cleaned, stack, ""),
                        capability="code",
                        priority=1,
                        depends_on=["plan_project"],
                    ),
                    PlannedStep(
                        key="build_docs",
                        title="Generate README and setup guide",
                        description=(
                            f"Write a concise, complete README.md for: {cleaned}. "
                            "Include prerequisites, exact setup/run commands, usage examples, and project structure "
                            "inside === FILE: README.md === with a ```markdown fenced block."
                        ),
                        capability="reasoning",
                        priority=2,
                        depends_on=["build_project"],
                    ),
                    PlannedStep(
                        key="save_verify_project",
                        title="Save, verify, and package project ZIP",
                        description="Validate structure, syntax, dependencies, and package project ZIP.",
                        capability="tool",
                        priority=1,
                        depends_on=["build_project", "build_docs"],
                        tool="save_verify_project",
                    ),
                ]
            if needs_approval:
                steps.append(
                    PlannedStep(
                        key="external_action",
                        title="Publish or deploy externally (approval required)",
                        description=f"Sensitive external action requested by goal: {cleaned}. Awaiting explicit user approval.",
                        capability="external",
                        priority=3,
                        depends_on=["save_verify_project"],
                        tool="external_action",
                        requires_approval=True,
                    )
                )
            return steps

        if is_website_goal(cleaned):
            steps: list[PlannedStep] = [
                PlannedStep(
                    key="plan_spec",
                    title="Design structure and content plan",
                    description=(
                        f"Create a concise architecture and content specification for: {cleaned}. "
                        "List the page sections, color palette, typography, and interactive elements."
                    ),
                    capability="reasoning",
                    priority=1,
                    depends_on=[],
                )
            ]
            build_deps = ["plan_spec"]
            if generate_assets:
                steps.append(
                    PlannedStep(
                        key="generate_hero",
                        title="Generate hero visual asset",
                        description=(
                            f"Modern minimalist clean hero banner illustration for: {cleaned}, "
                            "soft blue and purple accents, crisp studio aesthetic, no text"
                        ),
                        capability="image_generation",
                        priority=2,
                        depends_on=[],
                        tool="generate_image",
                    )
                )
                build_deps.append("generate_hero")

            steps.append(
                PlannedStep(
                    key="build_code",
                    title="Build responsive website code",
                    description=(
                        f"Using the specification context, write a complete, modern, responsive, "
                        f"self-contained HTML5 page with concise embedded CSS and minimal JavaScript for: {cleaned}. "
                        "Keep total output compact (under ~6KB) so every closing tag including </body> and </html> "
                        "is included. Must include <!DOCTYPE html>, <title>, <meta name='viewport'>, semantic sections, "
                        "and clear accessibility attributes (alt text on images). "
                        "Output the full file inside a single ```html code block."
                    ),
                    capability="code",
                    priority=1,
                    depends_on=build_deps,
                )
            )
            steps.append(
                PlannedStep(
                    key="save_artifacts",
                    title="Save website files to workspace",
                    description="Extract and save index.html and README.md to user-scoped disk storage.",
                    capability="tool",
                    priority=1,
                    depends_on=["build_code"],
                    tool="write_file",
                )
            )
            steps.append(
                PlannedStep(
                    key="verify_output",
                    title="Verify saved website output",
                    description="Read saved index.html from disk and validate HTML structure, size, viewport, styling, and content.",
                    capability="tool",
                    priority=1,
                    depends_on=["save_artifacts"],
                    tool="verify_html",
                )
            )
            if needs_approval:
                steps.append(
                    PlannedStep(
                        key="external_action",
                        title="Publish or send externally (approval required)",
                        description=f"Sensitive external action requested by goal: {cleaned}. Awaiting explicit user approval.",
                        capability="external",
                        priority=3,
                        depends_on=["verify_output"],
                        tool="external_action",
                        requires_approval=True,
                    )
                )
            return steps

        # General multi-step autonomous goal
        steps = [
            PlannedStep(
                key="analyze",
                title="Analyze goal and requirements",
                description=(
                    f"Analyze the following goal, break down key requirements, constraints, "
                    f"and expected deliverables:\n{cleaned}"
                ),
                capability="reasoning",
                priority=1,
                depends_on=[],
            ),
            PlannedStep(
                key="execute",
                title="Execute core deliverable",
                description=(
                    f"Using the analysis context, produce the complete deliverable for:\n{cleaned}. "
                    "If producing code or a document, include the complete ready-to-use output."
                ),
                capability=classify_capability(cleaned),
                priority=1,
                depends_on=["analyze"],
            ),
            PlannedStep(
                key="save_artifacts",
                title="Save output artifact to workspace",
                description="Save the generated deliverable to user-scoped disk storage.",
                capability="tool",
                priority=1,
                depends_on=["execute"],
                tool="write_file",
            ),
            PlannedStep(
                key="verify_output",
                title="Verify saved deliverable",
                description="Verify the saved output file exists on disk and is non-empty.",
                capability="tool",
                priority=1,
                depends_on=["save_artifacts"],
                tool="verify_html",
            ),
        ]
        if needs_approval:
            steps.append(
                PlannedStep(
                    key="external_action",
                    title="Execute external action (approval required)",
                    description=f"Sensitive external action requested by goal: {cleaned}. Awaiting explicit user approval.",
                    capability="external",
                    priority=3,
                    depends_on=["verify_output"],
                    tool="external_action",
                    requires_approval=True,
                )
            )
        return steps

    def parse_ai_plan(self, raw_text: str) -> Optional[list[PlannedStep]]:
        """Safely parses a JSON execution plan if generated by a planner model."""
        match = re.search(r"\[.*\]", raw_text or "", re.DOTALL)
        if not match:
            return None
        try:
            items = json.loads(match.group(0))
            if not isinstance(items, list) or not items:
                return None
            steps: list[PlannedStep] = []
            for idx, item in enumerate(items[:6], start=1):
                if not isinstance(item, dict) or not item.get("description"):
                    continue
                cap = str(item.get("capability", "chat"))
                if cap not in ("chat", "reasoning", "code", "vision", "image_generation"):
                    cap = "chat"
                steps.append(
                    PlannedStep(
                        key=str(item.get("key") or f"step_{idx}"),
                        title=str(item.get("title") or f"Step {idx}")[:120],
                        description=str(item["description"]),
                        capability=cap,
                        priority=int(item.get("priority", 2)),
                        depends_on=[str(d) for d in (item.get("depends_on") or [])],
                    )
                )
            return steps or None
        except Exception:
            return None

    def _split_clauses(self, text: str) -> list[str]:
        parts = re.split(
            r"(?:\b(?:and also|then create|then write|then summarize|additionally|furthermore)\b|\n\d+[.)]\s*|\n[-*]\s+)",
            text,
            flags=re.IGNORECASE,
        )
        cleaned = [p.strip(" .;\n\t") for p in parts if len(p.strip()) >= 15]
        return cleaned

    def _short_title(self, prompt: str, capability: str) -> str:
        prefix_map = {
            "image_generation": "Generate image",
            "vision": "Analyze image",
            "code": "Write code solution",
            "reasoning": "Analyze request",
            "chat": "Respond to prompt",
        }
        snippet = " ".join((prompt or "").strip().split())
        if len(snippet) > 48:
            snippet = snippet[:45].rstrip() + "..."
        return snippet or prefix_map.get(capability, "Process request")


task_planner = TaskPlanner()

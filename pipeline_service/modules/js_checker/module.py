from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from logger_config import logger
from modules.base import BaseModule
from modules.js_checker.settings import JSCheckerConfig
from pipeline.task import PipelineTask

_RUNNER_JS = Path(__file__).parent / "validate_runner.mjs"


class JSCheckerModule(BaseModule):

    def __init__(self, config: JSCheckerConfig) -> None:
        self.config = config

    async def startup(self) -> None:
        if not _RUNNER_JS.exists():
            logger.warning(f"validate_runner.mjs not found at {_RUNNER_JS}")

    async def process(self, task: PipelineTask) -> PipelineTask:
        logger.info(f"[JS_CHECK] '{task.stem}' start | js_code={len(task.js_code) if task.js_code else 0} bytes")

        if not task.js_code:
            task.failed = True
            task.failure_reason = "No JS code to validate"
            logger.warning(f"[JS_CHECK] '{task.stem}' skip — no JS code")
            return task

        result = await self._validate(task.js_code, task.osd)

        task.js_valid = result.get("passed", False)
        task.js_stages_run = result.get("stagesRun", [])
        task.js_metrics = result.get("metrics")
        task.js_module_load_ms = result.get("moduleLoadMs")
        task.js_execution_ms = result.get("executionMs")
        task.js_total_ms = result.get("totalMs")

        failures = result.get("failures", [])
        task.js_errors = []
        for f in failures:
            rule = f.get("rule", "UNKNOWN")
            detail = f.get("detail", "")
            task.js_errors.append(f"{rule}: {detail}" if detail else rule)

        if not task.js_valid:
            task.failed = True
            task.failure_reason = f"JS validation failed: {'; '.join(task.js_errors[:3])}"
            logger.warning(
                f"[JS_CHECK] '{task.stem}' FAIL | "
                f"stages={task.js_stages_run} | "
                f"errors={task.js_errors}"
            )
        else:
            m = task.js_metrics or {}
            bbox = m.get("bbox") or {}
            bbox_str = ""
            if bbox:
                mn = bbox.get("min") or {}
                mx = bbox.get("max") or {}

                def _f(d: dict, k: str) -> float:
                    # Tolerate missing keys and explicit `None` in values.
                    v = d.get(k)
                    try:
                        return float(v) if v is not None else 0.0
                    except (TypeError, ValueError):
                        return 0.0

                bbox_str = (
                    f"[{_f(mn,'x'):.2f},{_f(mn,'y'):.2f},{_f(mn,'z'):.2f}]→"
                    f"[{_f(mx,'x'):.2f},{_f(mx,'y'):.2f},{_f(mx,'z'):.2f}]"
                )
            load_ms = task.js_module_load_ms or 0
            exec_ms = task.js_execution_ms or 0
            total_ms = task.js_total_ms or 0
            logger.info(
                f"[JS_CHECK] '{task.stem}' PASS | "
                f"vertices={m.get('vertices', '?')} drawCalls={m.get('drawCalls', '?')} "
                f"depth={m.get('maxDepth', '?')} instances={m.get('instances', '?')} "
                f"texBytes={m.get('textureBytes', '?')} | "
                f"bbox={bbox_str} | "
                f"timing: load={load_ms/1000:.1f}s exec={exec_ms/1000:.1f}s total={total_ms/1000:.1f}s"
            )

        return task

    async def _validate(self, code: str, osd_json: str | None = None) -> dict:
        if not _RUNNER_JS.exists():
            return {"passed": False, "failures": [{"rule": "RUNNER_MISSING", "detail": str(_RUNNER_JS)}]}

        tmp_dir = None
        try:
            tmp_dir = tempfile.mkdtemp(prefix="jschecker_")
            code_path = os.path.join(tmp_dir, "module.mjs")
            with open(code_path, "w", encoding="utf-8") as f:
                f.write(code)

            inventory_requirements = self._build_geometry_inventory_requirements(osd_json)
            inventory_path = None
            if inventory_requirements:
                inventory_path = os.path.join(tmp_dir, "geometry_inventory_requirements.json")
                with open(inventory_path, "w", encoding="utf-8") as f:
                    json.dump(inventory_requirements, f, ensure_ascii=False)

            node_cwd = os.environ.get("NODE_CWD", str(_RUNNER_JS.parent))
            for candidate in [node_cwd, "/workspace", str(_RUNNER_JS.parent)]:
                if os.path.isdir(os.path.join(candidate, "node_modules")):
                    node_cwd = candidate
                    break

            args = [self.config.node_binary, str(_RUNNER_JS), code_path]
            if inventory_path is not None:
                args.append(inventory_path)

            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=node_cwd,
            )

            outer_timeout = self.config.execution_timeout_ms / 1000.0 + 8.0
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=outer_timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return {"passed": False, "failures": [{"rule": "TIMEOUT_EXCEEDED", "detail": "outer Python timeout"}]}

            if proc.returncode != 0:
                err_text = stderr.decode("utf-8", errors="replace").strip()
                return {"passed": False, "failures": [{"rule": "EXECUTION_THREW", "detail": err_text[:300]}]}

            result_text = stdout.decode("utf-8", errors="replace").strip()
            if not result_text:
                return {"passed": False, "failures": [{"rule": "EXECUTION_THREW", "detail": "empty runner output"}]}

            return json.loads(result_text)

        except json.JSONDecodeError:
            return {"passed": False, "failures": [{"rule": "EXECUTION_THREW", "detail": "invalid runner JSON"}]}
        except Exception as exc:
            logger.warning(f"Validator execution error: {exc}")
            return {"passed": False, "failures": [{"rule": "EXECUTION_THREW", "detail": str(exc)[:200]}]}
        finally:
            if tmp_dir:
                import shutil
                shutil.rmtree(tmp_dir, ignore_errors=True)

    @classmethod
    def _build_geometry_inventory_requirements(cls, osd_json: str | None) -> dict[str, Any] | None:
        """Convert structured OSD parts into cheap static geometry expectations."""
        if not osd_json:
            return None
        try:
            osd = json.loads(osd_json)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(osd, dict):
            return None

        features: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def add(kind: str, label: str, evidence: str, **extra: Any) -> None:
            key = (kind, label)
            if key in seen:
                return
            seen.add(key)
            features.append({
                "kind": kind,
                "label": label,
                "evidence": evidence[:180],
                **extra,
            })

        parts = osd.get("parts") if isinstance(osd.get("parts"), list) else []
        for part in parts:
            if not isinstance(part, dict):
                continue
            name = str(part.get("name") or "").strip()
            count_hint = str(part.get("count_hint") or "").strip()
            narrative = str(part.get("narrative") or "")
            text = cls._norm_text(" ".join([name, count_hint, narrative]))
            name_count_text = cls._norm_text(" ".join([name, count_hint]))
            evidence = f"part `{name or 'unnamed'}`"
            if count_hint:
                evidence += f" count_hint=`{count_hint}`"

            expected_count = cls._expected_count(count_hint)
            if expected_count >= 2 or cls._has_plural_any(name_count_text, cls._REPEATED_TERMS):
                # Static counts cannot prove semantic attachment, but a plan
                # with repeated objects should not compile to a single mesh.
                add(
                    "repeated_element",
                    name or "repeated part",
                    evidence,
                    minMeshConstructors=max(2, min(expected_count or 2, 6)),
                )
            if cls._has_any(text, cls._CURVED_TERMS):
                add("curved_attachment", name or "curved part", evidence)
            if cls._has_any(text, cls._NEGATIVE_SPACE_TERMS):
                add("negative_space", name or "opening", evidence)
            if cls._has_any(name_count_text, cls._RING_TERMS):
                add("ring_or_torus", name or "ring/tire", evidence)
            if cls._has_any(text, cls._LABEL_TERMS):
                add("flat_label", name or "label/decal", evidence)

        global_text = cls._norm_text(" ".join([
            str(osd.get("object_type") or ""),
            str(osd.get("scene_brief") or ""),
            str(osd.get("motif_hint") or ""),
            str(osd.get("notes") or ""),
        ]))
        if cls._has_any(global_text, cls._NEGATIVE_SPACE_TERMS):
            add("negative_space", "planned opening/cutout", "OSD scene_brief/notes")
        if cls._has_any(global_text, cls._RING_TERMS):
            add("ring_or_torus", "planned ring/tire", "OSD scene_brief/notes")
        if cls._has_any(global_text, cls._LABEL_TERMS):
            add("flat_label", "planned label/decal", "OSD scene_brief/notes")

        if not features:
            return None
        return {
            "version": 1,
            "source": "osd_geometry_inventory",
            "features": features[:12],
        }

    @staticmethod
    def _norm_text(text: str) -> str:
        return re.sub(r"[^a-z0-9#+ \-]+", " ", text.lower())

    @classmethod
    def _has_any(cls, text: str, terms: tuple[str, ...]) -> bool:
        return any(re.search(rf"(?<![a-z0-9]){re.escape(term)}s?(?![a-z0-9])", text) for term in terms)

    @staticmethod
    def _has_plural_any(text: str, terms: tuple[str, ...]) -> bool:
        return any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?:s|es)(?![a-z0-9])", text) for term in terms)

    @classmethod
    def _expected_count(cls, text: str) -> int:
        norm = cls._norm_text(text)
        counts = [int(n) for n in re.findall(r"\b([2-9]|[1-9][0-9]+)\b", norm)]
        for word, value in cls._NUMBER_WORDS.items():
            if re.search(rf"\b{word}\b", norm):
                counts.append(value)
        if "pair" in norm:
            counts.append(2)
        return max(counts, default=1)

    _NUMBER_WORDS = {
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
        "dozen": 12,
    }

    _REPEATED_TERMS = (
        "spoke", "slat", "key", "button", "leg", "window", "link", "petal",
        "stripe", "rail", "rung", "step", "tooth", "fin", "blade", "rotor",
        "propeller", "wheel", "knob", "peg", "post", "bar",
    )
    _CURVED_TERMS = (
        "handle", "handlebar", "strap", "cord", "cable", "hose", "pipe",
        "tube", "loop", "arch", "vine", "stem", "wire", "chain",
    )
    _NEGATIVE_SPACE_TERMS = (
        "hole", "opening", "cutout", "cut-out", "aperture", "slot", "hollow",
        "negative space", "through hole", "through-hole", "perforation",
    )
    _RING_TERMS = (
        "ring", "rim", "tire", "tyre", "hoop", "washer", "donut", "annulus",
    )
    _LABEL_TERMS = (
        "label", "logo", "text", "letter", "number", "sign", "word",
        "marking", "decal", "dial", "gauge", "print", "printed",
    )

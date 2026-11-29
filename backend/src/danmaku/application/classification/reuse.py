from dataclasses import dataclass

from danmaku.application.ports import Repository
from danmaku.domain.analysis import AnalysisInput, ReusableAnalysis
from danmaku.domain.inputs import Snapshot


@dataclass
class AnalysisReuse:
    run: AnalysisInput
    candidate: ReusableAnalysis
    classifications: list[dict]


def find_reusable_analysis(
    repository: Repository, owner_id: str, snapshot: Snapshot, run_id: str | None = None,
) -> AnalysisReuse | None:
    if snapshot.content_hash is None:
        return None
    target = repository.analysis_item_hashes(snapshot.id)
    if not target:
        return None
    for run, project_name in repository.reusable_runs(owner_id, snapshot.content_hash, run_id):
        source = target if run.snapshot_id == snapshot.id else repository.analysis_item_hashes(run.snapshot_id)
        if len(source) != len(target) or any(old != new for (_, old), (_, new) in zip(source, target)):
            continue
        results = repository.classification_data(run.id)
        if results.keys() != {key for key, _ in source}:
            continue
        chinese = _subtitle_name(repository, run.project_id, run.subtitle_version_id)
        japanese = _subtitle_name(repository, run.project_id, run.japanese_subtitle_version_id)
        if (run.subtitle_version_id and chinese is None) or (run.japanese_subtitle_version_id and japanese is None):
            continue
        config = run.config
        candidate = ReusableAnalysis(
            run_id=run.id, project_name=project_name, chinese_subtitle=chinese, japanese_subtitle=japanese,
            model=config.model if config else None, thinking_enabled=config.thinking_enabled if config else None,
            reasoning_effort=config.reasoning_effort if config and config.supports_reasoning_effort else None,
        )
        return AnalysisReuse(run, candidate, [
            {**results[old_key], "id": new_key} for (old_key, _), (new_key, _) in zip(source, target)
        ])
    return None


def _subtitle_name(repository: Repository, project_id: str, version_id: str | None) -> str | None:
    if version_id is None:
        return None
    subtitle = repository.subtitle(project_id, version_id)
    return (subtitle.filename or subtitle.format.upper()) if subtitle else None

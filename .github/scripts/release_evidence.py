"""Validate release admission before any checkout or operation with a write token."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPOSITORY = 'VVG-web/aurora-studio'
WORKFLOW = '.github/workflows/test.yml'
GOLDEN_STEP = 'Golden quality gate'
GOLDEN_JOBS = {'windows (1)', 'macos (1)'}
REQUIRED = (
    {'preflight', 'authors', 'secrets'}
    | {f'{platform} ({shard})' for platform in ('windows', 'macos') for shard in (1, 2, 3)}
    | {f'floor ({platform}, {shard})' for platform in ('windows-latest', 'macos-latest')
       for shard in (1, 2, 3)}
)
REQUIRED_STEPS = {
    'preflight': ('Version, CHANGELOG and panel agree', 'Engine compiles', 'Lint (ruff)',
                  'Portability rules for changed lines'),
    'authors': ('Commit authors are people',),
    'secrets': ('Scan pushed range', 'Scan tree and commit messages'),
}
REQUIRED_STEPS.update({
    name: ('Required native shard', 'Native suite', GOLDEN_STEP) if name in GOLDEN_JOBS
    else ('Required native shard', 'Native suite')
    for name in REQUIRED - REQUIRED_STEPS.keys()
})


def require(condition: bool, problem: str) -> None:
    if not condition:
        raise ValueError(problem)


def fields(run: dict) -> tuple[int, int, str, str]:
    require(run['repository']['full_name'] == REPOSITORY and
            run['head_repository']['full_name'] == REPOSITORY, 'unexpected run repository')
    require(run['path'] == WORKFLOW and run['event'] == 'push', 'unexpected workflow or trigger')
    require(run['status'] == 'completed' and run['conclusion'] == 'success', 'run did not pass')
    run_id, attempt, sha, branch = (run[key] for key in ('id', 'run_attempt', 'head_sha', 'head_branch'))
    require(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0, 'invalid run identity')
    require(isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha) is not None, 'invalid candidate SHA')
    require(isinstance(branch, str) and (branch == 'master' or branch.startswith('release/') and len(branch) > 8),
            'not a release branch')
    return run_id, attempt, sha, branch


def check_jobs(pages: list[dict], run_id: int, attempt: int, sha: str) -> None:
    seen = set()
    for page in pages:
        for job in page['jobs']:
            name = job['name']
            if name not in REQUIRED:
                continue
            require(name not in seen, f'duplicate required result: {name}')
            require(job['run_id'] == run_id and job['run_attempt'] == attempt and job['head_sha'] == sha,
                    f'job belongs to a different run, attempt or SHA: {name}')
            require(job['status'] == 'completed' and job['conclusion'] == 'success', f'job did not pass: {name}')
            for step_name in REQUIRED_STEPS[name]:
                matches = [step for step in job['steps'] if step['name'] == step_name]
                require(len(matches) == 1 and matches[0]['status'] == 'completed' and
                        matches[0]['conclusion'] == 'success', f'step did not pass: {name} / {step_name}')
            seen.add(name)
    require(seen == REQUIRED, 'missing required results: ' + ', '.join(sorted(REQUIRED - seen)))


def api(path: str, *, paginated: bool = False):
    args = ['gh', 'api'] + (['--paginate', '--slurp'] if paginated else [])
    return json.loads(subprocess.check_output([*args, path], timeout=35))


def main() -> int:
    try:
        require(os.environ['GITHUB_EVENT_NAME'] == 'workflow_run' and
                os.environ['GITHUB_REPOSITORY'] == REPOSITORY, 'not an authorized workflow_run')
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
        require(event['action'] == 'completed' and event['repository']['full_name'] == REPOSITORY,
                'unexpected event repository or activity')
        run_id, attempt, sha, branch = fields(event['workflow_run'])
        path = f'repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}'
        require(fields(api(path)) == (run_id, attempt, sha, branch), 'API run differs from the triggering run')
        check_jobs(api(path + '/jobs?per_page=100', paginated=True), run_id, attempt, sha)
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print(f'sha={sha}\nbranch={branch}', file=output)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f'Release admission refused: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

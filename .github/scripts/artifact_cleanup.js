'use strict';

function formatBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KiB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MiB`;
}

function matchesPrefix(name, prefix) {
  return name === prefix || name.startsWith(`${prefix}-`) || name.startsWith(`${prefix}_`);
}

function isReleaseBranch(headBranch) {
  return typeof headBranch === 'string' && /^v\d/.test(headBranch);
}

async function listAllArtifacts(github, owner, repo) {
  const all = [];
  let page = 1;
  while (true) {
    const resp = await github.rest.actions.listArtifactsForRepo({
      owner,
      repo,
      per_page: 100,
      page,
    });
    const batch = (resp && resp.data && Array.isArray(resp.data.artifacts))
      ? resp.data.artifacts
      : [];
    all.push(...batch);
    const total = resp && resp.data && typeof resp.data.total_count === 'number'
      ? resp.data.total_count
      : null;
    if (batch.length < 100 || (total !== null && all.length >= total)) {
      break;
    }
    page += 1;
  }
  return all;
}

async function getActiveRunIds(github, owner, repo) {
  const active = new Set();
  if (!github.rest.actions.listWorkflowRunsForRepo) return active;
  for (const status of ['in_progress', 'queued', 'waiting']) {
    const resp = await github.rest.actions.listWorkflowRunsForRepo({
      owner,
      repo,
      status,
      per_page: 100,
    });
    const runs = (resp && resp.data && Array.isArray(resp.data.workflow_runs))
      ? resp.data.workflow_runs
      : [];
    for (const run of runs) {
      if (run && run.id != null) active.add(Number(run.id));
    }
  }
  return active;
}

async function cleanupArtifacts({
  github,
  context,
  core,
  rules,
  dryRun = false,
  protectedRunIds = [],
}) {
  const logger = core || {
    info: (m) => console.log(m),
    warning: (m) => console.warn(m),
    setFailed: (m) => {
      throw new Error(m);
    },
  };
  const owner = context.repo.owner;
  const repo = context.repo.repo;
  const currentRunId = context.runId != null ? Number(context.runId) : null;

  const protectedIds = new Set(protectedRunIds.map((id) => Number(id)));
  if (currentRunId !== null) protectedIds.add(currentRunId);

  const activeRunIds = await getActiveRunIds(github, owner, repo);
  for (const id of activeRunIds) protectedIds.add(id);

  const allArtifacts = await listAllArtifacts(github, owner, repo);
  const nonExpired = allArtifacts.filter((a) => !a.expired);

  const managedSeen = new Set();
  const deleteCandidates = [];
  const retained = [];
  let totalManagedBytes = 0;

  for (const rule of rules) {
    const keepLatest = Math.max(0, Number(rule.keepLatest) || 0);
    const matching = nonExpired
      .filter((a) => !managedSeen.has(a.id) && rule.prefixes.some((p) => matchesPrefix(a.name || '', p)))
      .sort((a, b) => {
        const ta = Date.parse(a.created_at || '') || 0;
        const tb = Date.parse(b.created_at || '') || 0;
        if (tb !== ta) return tb - ta;
        return Number(b.id || 0) - Number(a.id || 0);
      });

    for (const a of matching) {
      managedSeen.add(a.id);
      totalManagedBytes += Number(a.size_in_bytes) || 0;
    }

    let keptRegular = 0;
    for (const artifact of matching) {
      const runId = artifact.workflow_run && artifact.workflow_run.id != null
        ? Number(artifact.workflow_run.id)
        : null;
      const headBranch = artifact.workflow_run ? artifact.workflow_run.head_branch : null;
      const isProtected =
        (runId !== null && protectedIds.has(runId)) ||
        isReleaseBranch(headBranch);

      if (isProtected) {
        retained.push({ artifact, rule: rule.name, reason: isReleaseBranch(headBranch) ? 'release-tag' : 'active-or-current-run' });
      } else if (keptRegular < keepLatest) {
        keptRegular += 1;
        retained.push({ artifact, rule: rule.name, reason: `latest-${keepLatest}` });
      } else {
        deleteCandidates.push({ artifact, rule: rule.name });
      }
    }
  }

  let deletedCount = 0;
  let removedBytes = 0;
  const failed = [];

  logger.info(`Artifact Cleanup Diagnostics for ${owner}/${repo} (dryRun=${dryRun})`);
  logger.info(`Total artifacts found: ${allArtifacts.length} (non-expired: ${nonExpired.length})`);
  logger.info(`Total managed artifacts: ${managedSeen.size} (${formatBytes(totalManagedBytes)})`);
  logger.info(`Protected run IDs: ${[...protectedIds].join(', ') || 'none'}`);

  for (const item of retained) {
    const a = item.artifact;
    logger.info(`[KEEP:${item.rule}:${item.reason}] ${a.name} (id=${a.id}, size=${formatBytes(a.size_in_bytes)})`);
  }

  for (const item of deleteCandidates) {
    const a = item.artifact;
    const size = Number(a.size_in_bytes) || 0;
    if (dryRun) {
      logger.info(`[DRY-RUN DELETE:${item.rule}] ${a.name} (id=${a.id}, size=${formatBytes(size)})`);
      deletedCount += 1;
      removedBytes += size;
      continue;
    }
    logger.info(`[DELETE:${item.rule}] ${a.name} (id=${a.id}, size=${formatBytes(size)})`);
    try {
      await github.rest.actions.deleteArtifact({
        owner,
        repo,
        artifact_id: a.id,
      });
      deletedCount += 1;
      removedBytes += size;
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      logger.warning(`Failed to delete artifact ${a.name} (id=${a.id}): ${msg}`);
      failed.push({ id: a.id, name: a.name, error: msg });
    }
  }

  const remainingBytes = Math.max(0, totalManagedBytes - removedBytes);
  const summary = {
    totalFound: allArtifacts.length,
    nonExpired: nonExpired.length,
    managedCount: managedSeen.size,
    retainedCount: retained.length,
    deletedCount,
    removedBytes,
    remainingManagedBytes: remainingBytes,
    failed,
    dryRun,
  };

  logger.info(
    `Cleanup complete: retained=${summary.retainedCount}, ` +
    `${dryRun ? 'wouldDelete' : 'deleted'}=${summary.deletedCount}, ` +
    `estimatedRemoved=${formatBytes(summary.removedBytes)}, ` +
    `remainingManaged=${formatBytes(summary.remainingManagedBytes)}`
  );
  logger.info('Note: GitHub billing storage usage recalculation can take approximately 6-12 hours.');

  if (failed.length > 0) {
    logger.setFailed(`Failed to delete ${failed.length} artifact(s): ${failed.map((f) => `${f.name}#${f.id}`).join(', ')}`);
  }

  return summary;
}

module.exports = {
  cleanupArtifacts,
  formatBytes,
  isReleaseBranch,
  listAllArtifacts,
  matchesPrefix,
};

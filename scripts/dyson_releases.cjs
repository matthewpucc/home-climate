"use strict";

const upstream = {owner: "cmgrayb", repo: "hass-dyson"};
const baseline = {tag: "v0.40.1", sha: "8b243a9a5ac1742e3221a7ed5601d14f238b161f"};
const stable = /^v?(\d+)\.(\d+)\.(\d+)$/;
const manual = /^v?\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?$/;

function compare(a, b) {
  const left = stable.exec(a);
  const right = stable.exec(b);
  for (let i = 1; i <= 3; i++) {
    const diff = Number(left[i]) - Number(right[i]);
    if (diff) return diff;
  }
  return 0;
}

function marker(tag) {
  return `<!-- hass-dyson-review:${tag.replace(/^v/, "")} -->`;
}

async function tracked(github, context) {
  const issues = await github.paginate(github.rest.issues.listForRepo, {
    ...context.repo, state: "all", creator: "github-actions[bot]", per_page: 100,
  });
  return new Set(issues.filter(i => !i.pull_request && i.user?.login === "github-actions[bot]")
    .map(i => i.body?.split("\n", 1)[0]));
}

async function discover({github, context, core}) {
  if (context.eventName === "pull_request") return [baseline];
  if (context.eventName === "workflow_dispatch") {
    const tag = context.payload.inputs?.tag || baseline.tag;
    if (!manual.test(tag)) throw new Error("Expected a version tag such as v0.40.1");
    if (tag === baseline.tag) return [baseline];
    const {data} = await github.rest.repos.getReleaseByTag({...upstream, tag});
    if (data.draft || data.tag_name !== tag) throw new Error("Expected a published release");
    return [await resolve(github, tag)];
  }
  if (context.eventName !== "schedule") throw new Error("Unexpected event");
  const releases = await github.paginate(github.rest.repos.listReleases, {
    ...upstream, per_page: 100,
  });
  const newer = releases.filter(r => !r.draft && !r.prerelease && stable.test(r.tag_name)
      && compare(r.tag_name, baseline.tag) > 0).map(r => r.tag_name).sort(compare);
  if (!newer.length) return [];
  const known = await tracked(github, context);
  const result = [];
  for (const tag of newer) {
    if (known.has(marker(tag))) continue;
    result.push(await resolve(github, tag));
    known.add(marker(tag));
  }
  core.info(`New stable releases to check: ${result.length}`);
  return result;
}

async function resolve(github, tag) {
  const {data} = await github.rest.repos.getCommit({...upstream, ref: "tags/" + tag});
  if (!/^[0-9a-f]{40}$/.test(data.sha)) throw new Error("Missing upstream commit");
  return {tag, sha: data.sha};
}

// This job has its own runner and uses only the trusted discovery job's metadata.
async function record({github, context, releases}) {
  if (context.eventName !== "schedule" ||
      context.ref !== "refs/heads/" + context.payload.repository.default_branch) {
    throw new Error("Only the scheduled default-branch run can open reviews");
  }
  const known = await tracked(github, context);
  const provider = "https://github.com/cmgrayb/hass-dyson";
  const {owner, repo} = context.repo;
  const here = `https://github.com/${owner}/${repo}`;
  for (const {tag, sha} of releases) {
    if (!stable.test(tag) || compare(tag, baseline.tag) <= 0 || !/^[0-9a-f]{40}$/.test(sha)) {
      throw new Error("Invalid release review");
    }
    if (known.has(marker(tag))) continue;
    const body = [
      marker(tag),
      `[Release ${tag}](${provider}/releases/tag/${tag}) · [Changes since ${baseline.tag}](${provider}/compare/${baseline.sha}...${sha}) · [Compatibility run](${here}/actions/runs/${context.runId})`,
      "",
      "- [ ] Check the stock callback and the optional frame patch in the linked run.",
      "- [ ] Review session changes, packet metadata, local-only routing and command timing.",
      "- [ ] Update the adapter, tests and reviewed version in a PR if needed.",
      "",
      "The workflow only exercises synthetic packets. It never upgrades the installed provider or authorizes a control handoff.",
    ].join("\n");
    await github.rest.issues.create({...context.repo, title: `Review hass_dyson ${tag} compatibility`, body});
    known.add(marker(tag));
  }
}

module.exports = {baseline, discover, record};

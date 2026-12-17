"use strict";

const fs = require("node:fs");

const upstream = {owner: "home-assistant", repo: "core"};
const pin = "requirements/homeassistant/requirements.txt";
const stable = /^20\d\d\.(?:[1-9]|1[0-2])\.(?:0|[1-9]\d{0,3})$/;
const branch = version => "automation/home-assistant-" + version;
const reportPath = version => "docs/home-assistant-releases/" + version + ".md";

function current() {
  const line = fs.readFileSync(pin, "utf8").trim();
  const version = line.replace(/^homeassistant==/, "");
  if (line !== "homeassistant==" + version || !stable.test(version)) throw Error("Invalid Core pin");
  return version;
}

function newer(version, previous) {
  if (!stable.test(version)) return false;
  const a = version.split(".").map(Number);
  const b = previous.split(".").map(Number);
  const first = a.findIndex((value, i) => value !== b[i]);
  return first >= 0 && a[first] > b[first];
}

async function latest(github) {
  const {data} = await github.rest.repos.getLatestRelease(upstream);
  if (data.draft || data.prerelease || !stable.test(data.tag_name)) return null;
  return data;
}

async function existing(github, context, version) {
  const {data} = await github.rest.pulls.list({
    ...context.repo, state: "all", head: context.repo.owner + ":" + branch(version),
    base: context.payload.repository.default_branch, per_page: 1,
  });
  return data[0];
}

async function discover({github, context, core}) {
  const version = (await latest(github))?.tag_name;
  if (!version || !newer(version, current())) {
    core.info("No newer stable Home Assistant Core release.");
    return "";
  }
  const pr = await existing(github, context, version);
  if (pr) {
    core.info("Already proposed in #" + pr.number);
    return "";
  }
  return version;
}

async function stage(version, get = fetch) {
  if (!newer(version, current())) throw Error("Expected a newer stable release");
  const response = await get("https://pypi.org/pypi/homeassistant/" + version + "/json",
    {signal: AbortSignal.timeout(15000)});
  if (!response.ok) throw Error("PyPI returned " + response.status);
  const {info, urls} = await response.json();
  if (info.name !== "homeassistant" || info.version !== version || info.yanked ||
      !urls.some(file => file.packagetype === "bdist_wheel" && !file.yanked)) {
    throw Error("PyPI has no usable wheel for this Core release");
  }
  fs.writeFileSync(pin, "homeassistant==" + version + "\n");
}

// Keep upstream markup, mentions and links out of the generated PR text.
function plain(text) {
  return text.replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/https?:\/\/\S+/gi, "").replace(/[^\p{L}\p{N} .,()+'/:_-]/gu, " ")
    .replace(/\s+/g, " ").trim();
}

// Monthly GitHub notes often contain only counts and a link to the announcement.
async function overview(github, release, previous, core) {
  const [year, month] = release.tag_name.split(".");
  if (previous.startsWith(year + "." + month + ".")) return "";
  const tag = year + "." + month + ".0";
  try {
    const first = release.tag_name === tag ? release :
      (await github.rest.repos.getReleaseByTag({...upstream, tag})).data;
    const link = first.body?.match(/https:\/\/www\.home-assistant\.io\/blog\/(\d{4})\/(\d\d)\/(\d\d)\/(release-\d{5,6})\//);
    if (!link || link[1] !== year || Number(link[2]) !== Number(month)) return "";
    const path = "source/_posts/" + link.slice(1).join("-") + ".markdown";
    const {data} = await github.rest.repos.getContent({
      owner: "home-assistant", repo: "home-assistant.io", path,
    });
    const post = Buffer.from(data.content, "base64").toString("utf8");
    const description = post.match(/^description: +(.+)$/m)?.[1];
    if (description) return "[Monthly overview](" + link[0] + ") · " + plain(description).slice(0, 500);
  } catch (error) {
    core.warning("Monthly announcement unavailable. Using the Core release notes.");
  }
  return "";
}

function highlights(body) {
  const subjects = (body || "").split(/\r?\n/)
    .filter(line => /^[-*] /.test(line))
    .map(line => plain(line.slice(2).split(/\s+\(\[?@/)[0]).slice(0, 160))
    .filter(line => line.length > 4 && !/^full changelog/i.test(line));
  const relevant = /climate|heater|temperature|thermostat|heat pump|hvac|bluetooth|govee|mqtt|dyson|prometheus|homekit|purifier|breaking change/i;
  const ranked = [...new Set(subjects)].sort((a, b) => Number(relevant.test(b)) - Number(relevant.test(a)));
  return ranked.slice(0, 6).map(line => "- " + line).join("\n") ||
    "The release has no itemized changes. Review the official notes linked above.";
}

function report(context, release, previous, monthly = "") {
  const version = release.tag_name;
  const project = "https://github.com/" + context.repo.owner + "/" + context.repo.repo;
  const source = "https://github.com/home-assistant/core";
  return [
    "# Home Assistant Core " + version,
    "",
    "Test pin update from " + previous + " to " + version + ".",
    "",
    "[Release notes](" + source + "/releases/tag/" + version + ") · " +
      "[Monthly changelog](https://www.home-assistant.io/changelogs/core-" + version.split(".").slice(0, 2).join(".") +
      ") · [Full comparison](" + source + "/compare/" + previous + "..." + version + ")",
    "",
    "## Selected release highlights",
    "",
    ...(monthly ? [monthly, ""] : []),
    highlights(release.body),
    "",
    "## Compatibility results",
    "",
    "[Passing test run](" + project + "/actions/runs/" + context.runId + ") on [base " +
      context.sha.slice(0, 7) + "](" + project + "/commit/" + context.sha + ") with the proposed pin.",
    "",
    "- Passed dependency checks and the full native Home Assistant suite, including Bluetooth freshness and purifier controls.",
    "- Passed release automation tests, integration ZIP validation and packaged controller and native tests.",
    "- Passed offline stock and patched Dyson callback checks against the reviewed provider.",
    "",
    "These checks use synthetic data. The update changes the test environment only. Installation and equipment control remain separate.",
    "",
  ].join("\n");
}

async function propose({github, context, version, core}) {
  const base = context.payload.repository.default_branch;
  const repo = context.repo;
  const previous = current();
  if (!["schedule", "workflow_dispatch"].includes(context.eventName) ||
      context.ref !== "refs/heads/" + base || !newer(version, previous)) {
    throw Error("Only a tested stable upgrade on the default branch can be proposed");
  }
  const release = await latest(github);
  const {data: tip} = await github.rest.repos.getCommit({...repo, ref: base});
  if (release?.tag_name !== version || tip.sha !== context.sha) {
    core.warning("The release or default branch changed during testing. Run again against the latest revision.");
    return;
  }
  if (await existing(github, context, version)) return;
  const body = report(context, release, previous, await overview(github, release, previous, core));
  const title = "Test Home Climate against Home Assistant Core " + version;
  const head = branch(version);
  const blob = (path, content) => ({mode: "100644", type: "blob", path, content});
  const {data: tree} = await github.rest.git.createTree({
    ...repo, base_tree: tip.commit.tree.sha,
    tree: [blob(pin, "homeassistant==" + version + "\n"), blob(reportPath(version), body)],
  });
  const {data: commit} = await github.rest.git.createCommit({
    ...repo, message: title, parents: [tip.sha], tree: tree.sha,
  });
  // Never force a branch, including one a maintainer may have edited.
  await github.rest.git.createRef({...repo, ref: "refs/heads/" + head, sha: commit.sha});
  let pr;
  try {
    ({data: pr} = await github.rest.pulls.create({...repo, title, base, head, body}));
  } catch (error) {
    core.error("The tested branch is ready. Check Settings > Actions > General > Allow GitHub Actions " +
      "to create and approve pull requests. Open the PR at https://github.com/" +
      repo.owner + "/" + repo.repo + "/compare/" + base + "..." + head + "?expand=1");
    throw error;
  }
  core.info(pr.html_url);
  await github.rest.pulls.requestReviewers({...repo, pull_number: pr.number, reviewers: [repo.owner]});
  await github.rest.issues.addAssignees({...repo, issue_number: pr.number, assignees: [repo.owner]});
}

module.exports = {pin, current, newer, discover, stage, overview, highlights, report, propose};

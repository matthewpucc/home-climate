"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {pin, current, newer, discover, stage, overview, highlights, report, propose} =
  require("../scripts/homeassistant_update.cjs");

function fixture(t) {
  const read = fs.readFileSync;
  t.mock.method(fs, "readFileSync", (name, ...args) =>
    name === pin ? "homeassistant==2026.11.1\n" : read(name, ...args));
  const sha = "1".repeat(40);
  const repo = {owner: "maintainer", repo: "example"};
  const context = {repo, runId: 123, sha, ref: "refs/heads/main", eventName: "schedule",
                   payload: {repository: {default_branch: "main"}}};
  const version = "2026.12.2";
  const release = {tag_name: version, body: "- Fix MQTT discovery ([@author] - [#7])"};
  const commits = [];
  const change = (name, data = {}) => async args => {
    commits.push({name, args});
    return {data};
  };
  const pulls = {
    list: async () => ({data: []}),
    create: change("pr", {number: 19, html_url: "example"}),
    requestReviewers: change("review"),
  };
  const repos = {
    getReleaseByTag: async () => ({data: {body: ""}}),
    getLatestRelease: async source => {
      assert.deepEqual(source, {owner: "home-assistant", repo: "core"});
      return {data: release};
    },
    getCommit: async () => ({data: {sha, commit: {tree: {sha: "base-tree"}}}}),
  };
  const github = {rest: {repos, pulls, issues: {addAssignees: change("assign")}, git: {
    createTree: change("tree", {sha: "tree"}), createCommit: change("commit", {sha: "commit"}),
    createRef: change("ref"),
  }}};
  return {github, context, version, release, commits, core: {info() {}, warning() {}, error() {}}};
}

test("calendar versions compare numerically, without prereleases or downgrades", () => {
  assert.ok(newer("2026.10.0", "2026.9.7"));
  assert.ok(newer("2027.1.10", "2027.1.9"));
  for (const value of ["2026.0.0", "2026.13.0", "2026.11.1", "2026.12.0b1", "2025.12.1",
                       "2026.12.2\nother", "2026.12.0.dev0", "2026.12.1; echo bad"]) {
    assert.equal(newer(value, "2026.11.1"), false);
  }
});

test("skip old, equal, draft, beta and already proposed releases, including closed PRs", async t => {
  const f = fixture(t);
  assert.equal(await discover(f), f.version);
  for (const release of [{tag_name: current()}, {tag_name: "2026.10.1"}, {draft: true},
                         {prerelease: true}, {tag_name: "2026.12.2rc1"}]) {
    f.github.rest.repos.getLatestRelease = async () => ({data: {tag_name: f.version, ...release}});
    assert.equal(await discover(f), "");
  }
  f.github.rest.repos.getLatestRelease = async () => ({data: f.release});
  f.github.rest.pulls.list = async args => {
    assert.equal(args.state, "all");
    assert.equal(args.head, "maintainer:automation/home-assistant-2026.12.2");
    return {data: [{number: 19, state: "closed"}]};
  };
  assert.equal(await discover(f), "");
  assert.deepEqual(f.commits, []);
});

test("only an exact non-yanked PyPI wheel can stage the pin", async t => {
  const {version} = fixture(t);
  const write = t.mock.method(fs, "writeFileSync", () => {});
  const data = {info: {name: "homeassistant", version}, urls: [{packagetype: "bdist_wheel", yanked: true}]};
  const get = async url => {
    assert.equal(url, "https://pypi.org/pypi/homeassistant/2026.12.2/json");
    return {ok: true, json: async () => data};
  };
  await assert.rejects(stage("2026.12.2rc1", get), /stable/);
  await assert.rejects(stage(version, async () => ({ok: false, status: 404})), /404/);
  await assert.rejects(stage(version, get), /wheel/);
  data.urls[0].yanked = false;
  data.info.version = "2026.12.1";
  await assert.rejects(stage(version, get), /wheel/);
  assert.equal(write.mock.callCount(), 0);
  data.info.version = version;
  await stage(version, get);
  assert.deepEqual(write.mock.calls.map(c => c.arguments), [[pin, "homeassistant==2026.12.2\n"]]);
});

test("the summary favors relevant subjects and strips upstream mentions and links", t => {
  const {context, release} = fixture(t);
  const lines = ["- Update media", release.body, "- [Fix climate](https://example.com) <b>@ping</b>",
                 "- Update media", "- Upgrade database", "- Update lights", "- Fix menus", "- Fix logins"];
  const text = highlights(lines.join("\r\n"));
  assert.match(text, /^- Fix MQTT discovery\n- Fix climate/);
  assert.doesNotMatch(text, /@|https:|[<>#]/);
  assert.equal(text.split("\n").length, 6);
  assert.match(report(context, release, current()), /actions\/runs\/123/);
  assert.match(highlights("Nothing listed"), /official notes/);
});

test("include official monthly overviews when crossing release months, with a safe fallback", async t => {
  const {github, release, core} = fixture(t);
  const body = "Read https://www.home-assistant.io/blog/2026/12/02/release-202612/";
  github.rest.repos.getReleaseByTag = async ({tag}) => ({data: {body: tag === "2026.12.0" ? body : ""}});
  github.rest.repos.getContent = async ({owner, repo, path}) => {
    if (owner !== "home-assistant" || repo !== "home-assistant.io" ||
        path !== "source/_posts/2026-12-02-release-202612.markdown") throw Error("unexpected");
    const content = Buffer.from('---\ndescription: "New voice support @everyone"\n---').toString("base64");
    return {data: {content}};
  };
  const monthly = await overview(github, release, "2026.11.1", core);
  assert.match(monthly, /New voice support/);
  assert.doesNotMatch(monthly, /@/);
  assert.equal(await overview(github, release, "2026.12.0", core), "");
  github.rest.repos.getContent = async () => { throw Error("unavailable"); };
  assert.equal(await overview(github, release, "2026.11.1", core), "");
});

test("write exactly a pin and a test report, request owner review and leave the PR open", async t => {
  const f = fixture(t);
  await propose(f);
  assert.deepEqual(f.commits.map(c => c.name), ["tree", "commit", "ref", "pr", "review", "assign"]);
  const [tree, commit, ref, pr, review, assign] = f.commits.map(c => c.args);
  assert.equal(tree.base_tree, "base-tree");
  assert.deepEqual(tree.tree.map(o => o.path), [pin, "docs/home-assistant-releases/2026.12.2.md"]);
  assert.equal(tree.tree[0].content, "homeassistant==2026.12.2\n");
  assert.equal(tree.tree[1].content, pr.body);
  assert.match(pr.body, /Fix MQTT discovery/);
  assert.deepEqual(commit.parents, [f.context.sha]);
  assert.equal(ref.ref, "refs/heads/" + pr.head);
  assert.equal(pr.base, "main");
  assert.equal(review.pull_number, 19);
  assert.deepEqual(review.reviewers, ["maintainer"]);
  assert.deepEqual(assign.assignees, ["maintainer"]);
});

test("refuse other refs, stale candidates, a moved main and duplicate PRs before writing", async t => {
  const f = fixture(t);
  await assert.rejects(propose({...f, context: {...f.context, eventName: "pull_request"}}));
  await assert.rejects(propose({...f, context: {...f.context, ref: "refs/heads/other"}}));
  await assert.rejects(propose({...f, version: "2026.11.1"}));
  await propose({...f, version: "2026.12.1"});
  await propose({...f, context: {...f.context, sha: "changed"}});
  f.github.rest.pulls.list = async () => ({data: [{number: 1}]});
  await propose(f);
  assert.deepEqual(f.commits, []);
});

test("surface the compare link when repository permissions block PR creation", async t => {
  const f = fixture(t);
  let message;
  f.core.error = text => { message = text; };
  f.github.rest.pulls.create = async () => { throw Error("Forbidden"); };
  await assert.rejects(propose(f), /Forbidden/);
  assert.match(message, /compare\/main\.\.\.automation\/home-assistant-2026\.12\.2/);
  assert.equal(f.commits.at(-1).name, "ref");
});

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {baseline, discover, record} = require("../scripts/dyson_releases.cjs");

const sha = "0123456789abcdef0123456789abcdef01234567";

function fixture(releases = []) {
  const reviews = [];
  const calls = [];
  const repos = {
    listReleases: "releases",
    getCommit: async args => {
      calls.push(args.ref);
      return {data: {sha}};
    },
    getReleaseByTag: async ({tag}) => ({data: releases.find(r => r.tag_name === tag)}),
  };
  const issues = {
    listForRepo: "issues",
    create: async data => reviews.push({...data, user: {login: "github-actions[bot]"}}),
  };
  const github = {
    rest: {repos, issues},
    paginate: async (method, options) => {
      assert.equal(options.per_page, 100);
      if (method === "releases") {
        assert.equal(options.repo, "hass-dyson");
        return releases;
      }
      assert.equal(method, "issues");
      assert.equal(options.state, "all");
      assert.equal(options.repo, "example");
      return reviews;
    },
  };
  const context = {
    eventName: "schedule", repo: {owner: "test", repo: "example"}, runId: 7,
    ref: "refs/heads/main", payload: {repository: {default_branch: "main"}},
  };
  return {github, context, core: {info() {}}, reviews, calls};
}

test("normal days only read metadata, excluding old, pinned and prerelease versions", async () => {
  const f = fixture([{tag_name:"v0.9.99"}, {tag_name:"v0.40.1"}, {tag_name:"v0.41.0-beta.9"},
    {tag_name:"v0.41.0", prerelease:true}, {tag_name:"v1.0.0", draft:true}, {tag_name:"v1.2.3\nrun"}]);
  assert.deepEqual(await discover(f), []);
  assert.deepEqual(f.calls, []);
  assert.deepEqual(f.reviews, []);
});

test("checks all new stable versions once, in numeric order, and links the exact run", async () => {
  const f = fixture(["v0.40.10", "v0.40.2", "0.40.2", "v1.0.0"].map(tag_name => ({tag_name})));
  const releases = await discover(f);
  assert.deepEqual(releases.map(r => r.tag), ["v0.40.2", "v0.40.10", "v1.0.0"]);
  assert.deepEqual(f.calls, ["tags/v0.40.2", "tags/v0.40.10", "tags/v1.0.0"]);
  await record({...f, releases});
  assert.equal(f.reviews.length, 3);
  assert.match(f.reviews[0].body, /example\/actions\/runs\/7/);
  assert.ok(f.reviews[0].body.includes(sha));
  f.reviews[0].state = "closed";
  await record({...f, releases});
  assert.equal(f.reviews.length, 3);
  assert.deepEqual(await discover(f), []);
});

test("only bot issues can suppress checks", async () => {
  const f = fixture([{tag_name:"v1.0.0"}]);
  const releases = await discover(f);
  await record({...f, releases});
  f.reviews[0].user.login = "unrelated";
  assert.deepEqual(await discover(f), releases);
});

test("PRs check the pin and manual runs can select a published beta without opening issues", async () => {
  const tag = "v0.41.0-beta.9";
  const f = fixture([{tag_name:tag, prerelease:true}]);
  f.context.eventName = "pull_request";
  assert.deepEqual(await discover(f), [baseline]);
  f.context.eventName = "workflow_dispatch";
  assert.deepEqual(await discover(f), [baseline]);
  f.context.payload.inputs = {tag};
  assert.deepEqual(await discover(f), [{tag, sha}]);
  await assert.rejects(record({...f, releases:[{tag:"v1.0.0", sha}]}), /default-branch/);
  f.context.payload.inputs.tag = "v1.2.3; echo";
  await assert.rejects(discover(f), /version tag/);
  assert.deepEqual(f.reviews, []);
});

test("review writes fail closed on a non-default branch or malformed metadata", async () => {
  const f = fixture();
  await assert.rejects(record({...f, releases:[{tag:"v1.0.0", sha:"unexpected"}]}), /Invalid/);
  f.context.ref = "refs/heads/other";
  await assert.rejects(record({...f, releases:[{tag:"v1.0.0", sha}]}), /default-branch/);
  assert.deepEqual(f.reviews, []);
});

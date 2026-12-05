import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { CLOUD_EDITION, billingUiVisible, hostedLoginVisible, isSelfHost, landingGate, normalizeEdition } from "../app/product/edition-model.mjs";
import { PLAN_TITLES, planLabel, planTitle, sourceLabel } from "../app/product/plan-model.ts";

const SELF_HOST = { mode: "self_host", auth_provider: "local", billing_enabled: false, signup: "invite_only", ee_features: [] };

test("normalizeEdition aceita o contrato do backend", () => {
  assert.deepEqual(normalizeEdition(SELF_HOST), SELF_HOST);
  assert.deepEqual(normalizeEdition({ ...CLOUD_EDITION, ee_features: ["sso", 3] }).ee_features, ["sso"]);
});

test("normalizeEdition: resposta inválida ou ausente cai em cloud (nunca meia-edição)", () => {
  for (const bad of [null, undefined, "x", [], {}, { ...SELF_HOST, mode: "other" }, { ...SELF_HOST, auth_provider: "x" }, { ...SELF_HOST, billing_enabled: "no" }, { ...SELF_HOST, signup: "x" }]) {
    assert.deepEqual(normalizeEdition(bad), CLOUD_EDITION);
  }
});

test("cloud = comportamento atual: landing, planos e botão hospedado visíveis", () => {
  assert.equal(isSelfHost(CLOUD_EDITION), false);
  assert.equal(landingGate(CLOUD_EDITION, true), "landing");
  assert.equal(landingGate(CLOUD_EDITION, false), "app");
  assert.equal(billingUiVisible(CLOUD_EDITION), true);
  assert.equal(hostedLoginVisible(CLOUD_EDITION), true);
});

test("self_host: / e /empresas redirecionam, sem renderizar landing antes da resposta", () => {
  assert.equal(landingGate(null, true), "pending");
  assert.equal(landingGate(SELF_HOST, true), "redirect");
  assert.equal(landingGate(SELF_HOST, false), "app");
  assert.equal(landingGate(null, false), "app");
});

test("self_host (ou cloud sem provedor de cobrança): planos, checkout e upgrade somem", () => {
  assert.equal(billingUiVisible(SELF_HOST), false);
  assert.equal(billingUiVisible({ ...SELF_HOST, billing_enabled: true }), false);
  assert.equal(billingUiVisible({ ...CLOUD_EDITION, billing_enabled: false }), false);
});

test("auth local esconde o botão hospedado (SSO/WorkOS); workos mantém", () => {
  assert.equal(hostedLoginVisible(SELF_HOST), false);
  assert.equal(hostedLoginVisible({ ...SELF_HOST, auth_provider: "workos" }), true);
});

test("plano community: rótulo 'Community', sem pill de trial/somente-leitura", () => {
  assert.equal(PLAN_TITLES.community, "Community");
  assert.equal(planTitle("community"), "Community");
  assert.equal(sourceLabel("community"), "Edição Community");
  const community = { account_type: "business", plan_key: "community", entitlement_source: "community", read_only: false };
  assert.equal(planLabel(community), null);
});

test("fiação: UI de plano usa a edição e a landing espera a resposta", () => {
  const ui = readFileSync(new URL("../app/product/plan-ui.tsx", import.meta.url), "utf8");
  for (const name of ["PlanBillingSection", "PersonalTeamUpgrade", "UpgradeToBusinessForm"]) assert.match(ui, new RegExp(`export function ${name}\\(props[^)]*\\) \\{ const edition = useEdition\\(\\); return billingUiVisible\\(edition\\)`));
  const login = readFileSync(new URL("../app/product/custom-login.tsx", import.meta.url), "utf8");
  assert.match(login, /hostedLoginVisible\(edition\) && <>/);
  const app = readFileSync(new URL("../app/product-app.tsx", import.meta.url), "utf8");
  assert.match(app, /landingGate\(edition, onLanding\)/);
  assert.match(app, /gate === "pending" \|\| gate === "redirect"\) return <Loading \/>/);
});

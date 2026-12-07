import assert from "node:assert/strict";
import test from "node:test";

import { CLOUD_EDITION, billingUiVisible, hostedLoginVisible, isSelfHost, landingGate, normalizeEdition, ssoOnlyLogin } from "../app/product/edition-model.mjs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { BillingGate, HostedLoginGate, LandingGate } from "../app/product/edition-gate.tsx";
import { getResolvedEdition, loadEdition, resetEditionStore, setEditionFetcher } from "../app/product/edition-store.ts";
import { PLAN_TITLES, planDialogCopy, planLabel, planTitle, sourceLabel } from "../app/product/plan-model.ts";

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

test("self_host: / e /empresas só redirecionam com resposta self_host; edição desconhecida = landing (otimista)", () => {
  assert.equal(landingGate(null, true), "landing");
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

test("auth oidc (enterprise): contrato aceito, botão hospedado visível e login só por SSO", () => {
  const OIDC = { ...SELF_HOST, auth_provider: "oidc", ee_features: ["sso"] };
  assert.deepEqual(normalizeEdition(OIDC), OIDC);
  assert.equal(hostedLoginVisible(OIDC), true);
  assert.equal(ssoOnlyLogin(OIDC), true);
  for (const other of [SELF_HOST, CLOUD_EDITION, null, undefined]) assert.equal(ssoOnlyLogin(other), false);
});

test("plano community: rótulo 'Community', sem pill de trial/somente-leitura", () => {
  assert.equal(PLAN_TITLES.community, "Community");
  assert.equal(planTitle("community"), "Community");
  assert.equal(sourceLabel("community"), "Edição Community");
  const community = { account_type: "business", plan_key: "community", entitlement_source: "community", read_only: false };
  assert.equal(planLabel(community), null);
});

const h = createElement;
const child = h("p", null, "CHILD");
const renderGate = (Gate, edition) => { resetEditionStore(edition); return renderToStaticMarkup(h(Gate, null, child)); };

test("render: self_host resolvido → wrappers de cobrança e SSO não renderizam nada na primeira passada", () => {
  assert.equal(renderGate(BillingGate, SELF_HOST), "");
  assert.equal(renderGate(HostedLoginGate, SELF_HOST), "");
});
test("render: edição desconhecida (null) também não renderiza cobrança nem SSO", () => {
  assert.equal(renderGate(BillingGate, null), "");
  assert.equal(renderGate(HostedLoginGate, null), "");
});
test("render: cloud resolvida → cobrança e SSO renderizam como hoje", () => {
  assert.match(renderGate(BillingGate, CLOUD_EDITION), /CHILD/);
  assert.match(renderGate(HostedLoginGate, CLOUD_EDITION), /CHILD/);
});
test("render: landing com edição null renderiza a landing (SSR da cloud intacto); self_host mostra o redirecionamento", () => {
  const props = { landing: h("main", null, "LANDING"), redirecting: h("main", null, "REDIRECT") };
  assert.match(renderToStaticMarkup(h(LandingGate, { edition: null, ...props })), /LANDING/);
  assert.match(renderToStaticMarkup(h(LandingGate, { edition: CLOUD_EDITION, ...props })), /LANDING/);
  assert.match(renderToStaticMarkup(h(LandingGate, { edition: SELF_HOST, ...props })), /REDIRECT/);
});

test("store: sucesso fica em cache; falha NÃO fica presa e a próxima chamada tenta de novo", async () => {
  resetEditionStore();
  let calls = 0; let fail = true;
  setEditionFetcher(async () => { calls += 1; if (fail) throw new Error("down"); return SELF_HOST; });
  assert.deepEqual(await loadEdition(), CLOUD_EDITION);
  assert.equal(getResolvedEdition(), null);
  fail = false;
  assert.deepEqual(await loadEdition(), SELF_HOST);
  assert.deepEqual(getResolvedEdition(), SELF_HOST);
  await loadEdition();
  assert.equal(calls, 2);
  resetEditionStore();
});

test("planDialogCopy sem UI de cobrança: nenhum CTA de plano e texto neutro", () => {
  for (const code of ["personal_no_members", "seat_limit", "trial_expired", "read_only", "space_limit", "api_key_limit", "data_source_limit", "active_document_limit", "feature_unavailable", "provider_unavailable", "usage_limit"]) {
    const copy = planDialogCopy({ code, limit: 3, used: 3 }, { plan: { account_type: "business" }, role: "owner", billing: false });
    assert.equal(copy.cta, "none", code);
    assert.doesNotMatch(`${copy.title} ${copy.message}`, /plano|assin|Assine|empresa/i, code);
  }
  assert.equal(planDialogCopy({ code: "seat_limit", limit: 3, used: 3 }, { plan: { account_type: "business" }, role: "owner" }).cta, "plans");
});

// Lógica pura da edição (GET /meta/edition, ADR-0024). Sem React nem fetch — testável com node:test.
// Cloud é o padrão: qualquer resposta ausente, inválida ou falha de rede cai aqui e o produto se comporta como hoje.

/** @typedef {{ mode: "cloud" | "self_host", auth_provider: "workos" | "local", billing_enabled: boolean, signup: "open" | "invite_only", ee_features: string[] }} Edition */

/** @type {Edition} */
export const CLOUD_EDITION = Object.freeze({ mode: "cloud", auth_provider: "workos", billing_enabled: true, signup: "open", ee_features: [] });

/** Valida o corpo de /meta/edition; qualquer campo fora do contrato derruba tudo para cloud (nunca meia-edição). */
export function normalizeEdition(raw) {
  if (typeof raw !== "object" || raw === null) return CLOUD_EDITION;
  const { mode, auth_provider: authProvider, billing_enabled: billing, signup, ee_features: features } = raw;
  if (mode !== "cloud" && mode !== "self_host") return CLOUD_EDITION;
  if (authProvider !== "workos" && authProvider !== "local") return CLOUD_EDITION;
  if (typeof billing !== "boolean") return CLOUD_EDITION;
  if (signup !== "open" && signup !== "invite_only") return CLOUD_EDITION;
  return { mode, auth_provider: authProvider, billing_enabled: billing, signup, ee_features: Array.isArray(features) ? features.filter((item) => typeof item === "string") : [] };
}

export const isSelfHost = (edition) => edition?.mode === "self_host";

/** Planos, checkout, upgrade e fatura só existem na nuvem com provedor de cobrança configurado. */
export const billingUiVisible = (edition) => !isSelfHost(edition) && edition?.billing_enabled !== false;

/** O botão hospedado ("Continuar com SSO ou outro método", WorkOS) some com login local. */
export const hostedLoginVisible = (edition) => edition?.auth_provider !== "local";

/**
 * Landing pública ("/" e "/empresas"): `edition === null` = ainda carregando → "pending" (sem renderizar a landing,
 * para self_host não piscar marketing); self_host → "redirect" para /login; cloud → "landing".
 */
export function landingGate(edition, onLandingPath) {
  if (!onLandingPath) return "app";
  if (edition === null || edition === undefined) return "pending";
  return isSelfHost(edition) ? "redirect" : "landing";
}

export const SELF_HOST_LANDING_TARGET = "/login";

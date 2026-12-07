// Lógica pura da edição (GET /meta/edition, ADR-0024). Sem React nem fetch — testável com node:test.
// Cloud é o padrão: qualquer resposta ausente, inválida ou falha de rede cai aqui e o produto se comporta como hoje.

/** @typedef {{ mode: "cloud" | "self_host", auth_provider: "workos" | "local" | "oidc", billing_enabled: boolean, signup: "open" | "invite_only", ee_features: string[] }} Edition */

/** @type {Edition} */
export const CLOUD_EDITION = Object.freeze({ mode: "cloud", auth_provider: "workos", billing_enabled: true, signup: "open", ee_features: [] });

/** Valida o corpo de /meta/edition; qualquer campo fora do contrato derruba tudo para cloud (nunca meia-edição). */
export function normalizeEdition(raw) {
  if (typeof raw !== "object" || raw === null) return CLOUD_EDITION;
  const { mode, auth_provider: authProvider, billing_enabled: billing, signup, ee_features: features } = raw;
  if (mode !== "cloud" && mode !== "self_host") return CLOUD_EDITION;
  if (authProvider !== "workos" && authProvider !== "local" && authProvider !== "oidc") return CLOUD_EDITION;
  if (typeof billing !== "boolean") return CLOUD_EDITION;
  if (signup !== "open" && signup !== "invite_only") return CLOUD_EDITION;
  return { mode, auth_provider: authProvider, billing_enabled: billing, signup, ee_features: Array.isArray(features) ? features.filter((item) => typeof item === "string") : [] };
}

export const isSelfHost = (edition) => edition?.mode === "self_host";

/** Planos, checkout, upgrade e fatura só existem na nuvem com provedor de cobrança configurado (edição desconhecida = false). */
export const billingUiVisible = (edition) => Boolean(edition) && !isSelfHost(edition) && edition.billing_enabled !== false;

/** O botão hospedado ("Continuar com SSO ou outro método", WorkOS) some com login local. */
export const hostedLoginVisible = (edition) => Boolean(edition) && edition.auth_provider !== "local";

/** SSO OIDC (enterprise): o IdP é o único caminho de entrada; senha, cadastro e recuperação de senha somem. Edição desconhecida = false. */
export const ssoOnlyLogin = (edition) => Boolean(edition) && edition.auth_provider === "oidc";

/**
 * Landing pública ("/" e "/empresas"): render otimista — edição desconhecida (null) = "landing" (SSR idêntico ao da cloud);
 * o cliente só redireciona para /login quando a resposta for self_host.
 */
export function landingGate(edition, onLandingPath) {
  if (!onLandingPath) return "app";
  return isSelfHost(edition) ? "redirect" : "landing";
}

export const SELF_HOST_LANDING_TARGET = "/login";

// Gates de UI por edição. Edição desconhecida (null) não renderiza cobrança nem SSO; a landing é otimista (null = landing).
import type { ReactNode } from "react";
import { billingUiVisible, hostedLoginVisible, landingGate } from "./edition-model.mjs";
import { useEditionState } from "./edition-store";

export function BillingGate({ children }: { children: ReactNode }) { return billingUiVisible(useEditionState()) ? <>{children}</> : null; }
export function HostedLoginGate({ children }: { children: ReactNode }) { return hostedLoginVisible(useEditionState()) ? <>{children}</> : null; }
/** Landing pública: cloud (e edição ainda desconhecida) renderiza a landing; self_host mostra `redirecting` enquanto o cliente navega. */
export function LandingGate({ edition, landing, redirecting }: { edition: Parameters<typeof landingGate>[0]; landing: ReactNode; redirecting: ReactNode }) {
  return <>{landingGate(edition, true) === "redirect" ? redirecting : landing}</>;
}

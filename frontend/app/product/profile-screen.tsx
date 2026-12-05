"use client";

import { Building2, Mail, UserRound } from "lucide-react";
import type { ReactNode } from "react";
import { Enter } from "../ui";
import { AvatarBadge } from "./account-menu";
import { displayNameFromEmail } from "./account-helpers";
import { type Company, type User, roleLabel } from "./types-and-api";

const cardClass = "rounded-lg border border-[var(--card-edge)] bg-[var(--surface-raised)] p-5";

function Section({ icon: Icon, title, description, children }: { icon: typeof UserRound; title: string; description?: string; children: ReactNode }) {
  return <section className={cardClass} aria-labelledby={`profile-${title}`}>
    <h2 id={`profile-${title}`} className="flex items-center gap-2 text-base font-semibold text-ink"><Icon size={18} className="text-primary" aria-hidden="true" />{title}</h2>
    {description && <p className="mt-1 text-sm text-muted-foreground">{description}</p>}
    <div className="mt-4">{children}</div>
  </section>;
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <div className="min-w-0"><dt className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{label}</dt><dd className="mt-1 break-words text-sm text-ink">{children}</dd></div>;
}

export function ProfileScreen({ user, company }: { user: User; company: Company }) {
  const name = displayNameFromEmail(user.email) || user.email;
  const since = user.created_at ? new Date(user.created_at) : null;
  return <Enter variant="fade" className="mx-auto max-w-3xl space-y-4">
    <h1 className="text-2xl font-semibold text-ink">Perfil</h1>
    <section className={`${cardClass} flex items-center gap-4`} aria-label="Resumo da conta">
      <AvatarBadge user={user} size={64} />
      <div className="min-w-0"><p className="truncate text-lg font-semibold text-ink">{name}</p><p className="truncate text-sm text-muted-foreground">{user.email}</p></div>
    </section>
    <Section icon={Mail} title="Conta">
      <dl className="grid gap-4 sm:grid-cols-2">
        <Field label="Nome">{name}</Field>
        <Field label="E-mail">{user.email}</Field>
        {since && !Number.isNaN(since.getTime()) && <Field label="Membro desde"><time dateTime={user.created_at}>{since.toLocaleDateString("pt-BR", { dateStyle: "long" })}</time></Field>}
      </dl>
    </Section>
    <Section icon={Building2} title="Organização">
      <dl className="grid gap-4 sm:grid-cols-2"><Field label="Organização atual">{company.name}</Field><Field label="Papel">{roleLabel(company.role)}</Field></dl>
    </Section>
  </Enter>;
}

"use client";

import { HardDrive } from "lucide-react";
import type { LibraryNode } from "./types-and-api";
import { ProviderLogo, type ProviderLogoName } from "../provider-logo";

export function SourceIcon({ node }: { node: Pick<LibraryNode, "name" | "source_provider"> }) {
  const provider = node.source_provider ?? ({ "google drive": "google_drive", onedrive: "onedrive", sharepoint: "sharepoint", notion: "notion", clickup: "clickup" } as Record<string, string | undefined>)[node.name.trim().toLowerCase()];
  return provider && ["google", "google_drive", "google_drive_sa", "onedrive", "sharepoint", "notion", "clickup", "github", "teams"].includes(provider)
    ? <ProviderLogo provider={provider as ProviderLogoName} size={18} />
    : <HardDrive aria-hidden="true" size={18} />;
}

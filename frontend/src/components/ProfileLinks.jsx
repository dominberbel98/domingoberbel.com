import React from "react";
import { useT } from "../i18n";

/**
 * LinkedIn, GitHub and email, as terminal-style chips.
 *
 * The site had no link to its owner's profiles anywhere a visitor could see:
 * they were only in the no-JavaScript fallback in index.html, which React
 * replaces on mount. A recruiter had to ask the chat for them.
 *
 * The same addresses as index.html's fallback and its JSON-LD `sameAs`.
 */
const LINKS = [
  { key: "linkedin", href: "https://www.linkedin.com/in/domingo-berbel", external: true },
  { key: "github", href: "https://github.com/dominberbel98", external: true },
  { key: "email", href: "mailto:info@domingoberbel.com", external: false },
];

export default function ProfileLinks({ className = "" }) {
  const tr = useT();
  return (
    <ul aria-label={tr.app.links.label} className={`flex flex-wrap gap-1.5 normal-case ${className}`}>
      {LINKS.map((link) => (
        <li key={link.key}>
          <a
            href={link.href}
            {...(link.external ? { target: "_blank", rel: "noopener noreferrer" } : {})}
            className="inline-flex items-center min-h-[32px] px-2.5 border border-[#00FF41]/30 rounded font-headline text-[0.78rem] tracking-wide text-[#00FF41]/80 hover:text-[#00FF41] hover:bg-[#00FF41]/10 hover:border-[#00FF41]/60 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41] transition-colors"
          >
            {tr.app.links[link.key]}
          </a>
        </li>
      ))}
    </ul>
  );
}

import { SAML, type Profile } from "@node-saml/node-saml";
import type { NextRequest } from "next/server";

// Entra claim URIs (what Entra emits by default for a SAML enterprise app).
const CLAIM_EMAIL = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress";
const CLAIM_UPN = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name";
const CLAIM_GROUPS = "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups";
const CLAIM_TENANT = "http://schemas.microsoft.com/identity/claims/tenantid";

function env(name: string): string {
  const v = process.env[name];
  if (!v) throw new Error(`${name} is not set`);
  return v;
}

export function baseUrl(req: NextRequest): string {
  if (process.env.APP_BASE_URL) return process.env.APP_BASE_URL.replace(/\/$/, "");
  const proto = req.headers.get("x-forwarded-proto") ?? "http";
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host") ?? "localhost:3000";
  return `${proto}://${host}`;
}

export function acsUrl(req: NextRequest): string {
  return `${baseUrl(req)}/api/auth/saml/acs`;
}

export function spEntityId(req: NextRequest): string {
  return process.env.SAML_SP_ENTITY_ID ?? baseUrl(req);
}

export function getSaml(req: NextRequest): SAML {
  return new SAML({
    entryPoint: env("SAML_ENTRY_POINT"), // Entra: "Login URL"
    issuer: spEntityId(req), // Entra: "Identifier (Entity ID)"
    callbackUrl: acsUrl(req), // Entra: "Reply URL (ACS)"
    idpIssuer: env("SAML_IDP_ISSUER"), // Entra: "Microsoft Entra Identifier"
    idpCert: env("SAML_IDP_CERT").replace(/\\n/g, "\n"), // Entra: signing certificate (Base64)
    audience: spEntityId(req),
    wantAssertionsSigned: true,
    wantAuthnResponseSigned: false, // Entra signs the assertion by default, not the Response
    identifierFormat: null, // let the IdP choose (Entra default: persistent)
    disableRequestedAuthnContext: true, // Entra rejects some RequestedAuthnContext values
    acceptedClockSkewMs: 120_000,
  });
}

function first(v: unknown): string | undefined {
  if (Array.isArray(v)) return first(v[0]);
  return typeof v === "string" && v ? v : undefined;
}

export interface SamlIdentity {
  subject: string;
  groups: string[];
}

/** Extract the user identity from a validated assertion; throws if not authorised. */
export function identityFromProfile(profile: Profile): SamlIdentity {
  const attrs = profile as unknown as Record<string, unknown>;

  const expectedTenant = process.env.SAML_TENANT_ID;
  if (expectedTenant && first(attrs[CLAIM_TENANT]) !== expectedTenant) {
    throw new Error("assertion is from an unexpected tenant");
  }

  // NameID is opaque/persistent in Entra, so use the UPN/email claim as the identity.
  const subject = first(attrs[CLAIM_UPN]) ?? first(attrs[CLAIM_EMAIL]);
  if (!subject) throw new Error("assertion has no UPN/email claim");

  const raw = attrs[CLAIM_GROUPS];
  const groups = Array.isArray(raw) ? raw.map(String) : raw ? [String(raw)] : [];

  const allowed = (process.env.SAML_ALLOWED_GROUPS ?? "").split(",").map((s) => s.trim()).filter(Boolean);
  if (allowed.length && !groups.some((g) => allowed.includes(g))) {
    throw new Error("user is not in an allowed group");
  }
  return { subject, groups };
}

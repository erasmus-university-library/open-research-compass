import { NextRequest, NextResponse } from "next/server";
import { signSession, SESSION_COOKIE, MAX_AGE } from "../../../../../lib/session";
import { baseUrl, getSaml, identityFromProfile } from "../../../../../lib/saml";

export async function POST(req: NextRequest) {
  const form = await req.formData();
  const samlResponse = form.get("SAMLResponse")?.toString();
  const fail = (code: string) =>
    NextResponse.redirect(new URL(`/login?error=${code}`, baseUrl(req)), 303);
  if (!samlResponse) return fail("missing");

  let subject: string;
  try {
    const { profile } = await getSaml(req).validatePostResponseAsync({ SAMLResponse: samlResponse });
    if (!profile) return fail("invalid");
    subject = identityFromProfile(profile).subject;
  } catch (err) {
    console.error("SAML login failed:", err);
    return fail("denied");
  }

  const res = NextResponse.redirect(new URL("/", baseUrl(req)), 303);
  res.cookies.set(SESSION_COOKIE, await signSession(subject), {
    httpOnly: true,
    secure: baseUrl(req).startsWith("https://"),
    sameSite: "lax",
    maxAge: MAX_AGE,
    path: "/",
  });
  return res;
}

import { NextRequest, NextResponse } from "next/server";
import { signSession, SESSION_COOKIE, MAX_AGE } from "../../../../lib/session";

function baseUrl(req: NextRequest): string {
  const proto = req.headers.get("x-forwarded-proto") ?? "http";
  const host = req.headers.get("host") ?? "localhost:3000";
  return `${proto}://${host}`;
}

export async function POST(req: NextRequest) {
  const form = await req.formData();
  const username = form.get("username")?.toString() ?? "";
  const password = form.get("password")?.toString() ?? "";

  const expectedUser = process.env.AUTH_USER ?? "admin";
  const expectedPass = process.env.AUTH_PASSWORD ?? "";

  if (!expectedPass || username !== expectedUser || password !== expectedPass) {
    return NextResponse.redirect(new URL("/login?error=1", baseUrl(req)));
  }

  const token = await signSession(username);
  const res = NextResponse.redirect(new URL("/", baseUrl(req)));
  res.cookies.set(SESSION_COOKIE, token, {
    httpOnly: true,
    secure: req.headers.get("x-forwarded-proto") === "https",
    sameSite: "lax",
    maxAge: MAX_AGE,
    path: "/",
  });
  return res;
}

import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE } from "../../../../lib/session";

export async function GET(req: NextRequest) {
  const proto = req.headers.get("x-forwarded-proto") ?? "http";
  const host = req.headers.get("host") ?? "localhost:3000";
  const res = NextResponse.redirect(new URL("/login", `${proto}://${host}`));
  res.cookies.delete(SESSION_COOKIE);
  return res;
}

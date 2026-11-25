import { NextRequest, NextResponse } from "next/server";
import { getSaml } from "../../../../../lib/saml";

export async function GET(req: NextRequest) {
  const url = await getSaml(req).getAuthorizeUrlAsync("", undefined, {});
  return NextResponse.redirect(url);
}

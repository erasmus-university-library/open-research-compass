import { NextRequest } from "next/server";
import { generateServiceProviderMetadata } from "@node-saml/node-saml";
import { acsUrl, spEntityId } from "../../../../../lib/saml";

export async function GET(req: NextRequest) {
  const xml = generateServiceProviderMetadata({
    issuer: spEntityId(req),
    callbackUrl: acsUrl(req),
    wantAssertionsSigned: true,
  });
  return new Response(xml, { headers: { "content-type": "application/samlmetadata+xml" } });
}

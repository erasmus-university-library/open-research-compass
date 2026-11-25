export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  const { error } = await searchParams;

  return (
    <div className="flex flex-1 flex-col items-center justify-center bg-white px-6 min-h-screen">
      <div className="w-full max-w-sm flex flex-col gap-8">
        <div className="flex flex-col gap-2 text-center">
          <h1 className="text-3xl font-semibold tracking-tight text-[#002328]">
            Open Research Compass
          </h1>
          <p className="text-sm text-[#002328]/60">Sign in to continue</p>
        </div>

        {error && (
          <p className="rounded-[0.4rem] border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
            {error === "denied"
              ? "Sign-in was rejected. You may not have access to this application."
              : "Sign-in failed. Please try again."}
          </p>
        )}

        <a
          href="/api/auth/saml/login"
          className="flex h-10 items-center justify-center rounded-[1.2rem] bg-[#0c8066] text-sm font-medium text-white transition-colors hover:bg-[#002328]"
        >
          Sign in with SSO
        </a>
      </div>
    </div>
  );
}

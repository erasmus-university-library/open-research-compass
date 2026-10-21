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

        <form action="/api/auth/login" method="POST" className="flex flex-col gap-4">
          {error && (
            <p className="rounded-[0.4rem] border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
              Invalid username or password.
            </p>
          )}

          <div className="flex flex-col gap-1.5">
            <label htmlFor="username" className="text-sm font-medium text-[#002328]">
              Username
            </label>
            <input
              id="username"
              name="username"
              type="text"
              required
              autoComplete="username"
              className="h-10 rounded-[0.4rem] border border-[#e3dad8] px-3 text-sm text-[#002328] outline-none focus:border-[#0c8066] focus:ring-1 focus:ring-[#0c8066]"
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="password" className="text-sm font-medium text-[#002328]">
              Password
            </label>
            <input
              id="password"
              name="password"
              type="password"
              required
              autoComplete="current-password"
              className="h-10 rounded-[0.4rem] border border-[#e3dad8] px-3 text-sm text-[#002328] outline-none focus:border-[#0c8066] focus:ring-1 focus:ring-[#0c8066]"
            />
          </div>

          <button
            type="submit"
            className="h-10 rounded-[1.2rem] bg-[#0c8066] text-sm font-medium text-white transition-colors hover:bg-[#002328]"
          >
            Sign in
          </button>
        </form>
      </div>
    </div>
  );
}

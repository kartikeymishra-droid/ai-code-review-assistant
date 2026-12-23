"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { Button, Empty, ErrorNotice, Loading } from "@/components/ui";
import { api, useApi } from "@/lib/api";

interface Options {
  github: boolean;
  demo_users: { login: string; workspace: string }[];
}

function SignIn() {
  const { data, error, reload } = useApi<Options>("/auth/options");
  const failed = useSearchParams().get("error") === "github";
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function demo(login: string) {
    setBusy(true);
    setProblem(null);
    try {
      await api("/auth/demo", { method: "POST", body: { login } });
      window.location.assign("/");
    } catch (e) {
      setProblem((e as Error).message);
      setBusy(false);
    }
  }

  if (error) return <ErrorNotice message={error.message} onRetry={reload} />;
  if (!data) return <Loading label="Loading sign-in options" />;
  return (
    <div className="space-y-6">
      {failed && <ErrorNotice message="GitHub sign-in did not complete. Try again." />}
      {problem && <ErrorNotice message={problem} />}
      {data.github && (
        <a
          href="/api/auth/github/login"
          className="inline-block rounded bg-accent px-4 py-2 font-medium text-on-accent hover:opacity-90"
        >
          Sign in with GitHub
        </a>
      )}
      {data.demo_users.length > 0 && (
        <section className="rounded border border-line bg-sheet p-5">
          <h2 className="font-semibold">Demo users</h2>
          <p className="mt-1 text-muted">
            For local development only. Each user sees one workspace with synthetic data, so you can
            check that they are kept apart.
          </p>
          <div className="mt-4 flex flex-wrap gap-3">
            {data.demo_users.map((u, i) => (
              <Button key={u.login} primary={i === 0} disabled={busy} onClick={() => demo(u.login)}>
                {u.login} ({u.workspace})
              </Button>
            ))}
          </div>
        </section>
      )}
      {!data.github && data.demo_users.length === 0 && (
        <Empty title="No sign-in method is configured">
          Set up the GitHub App as described in the README, then restart the API.
        </Empty>
      )}
    </div>
  );
}

export default function LoginPage() {
  return (
    <main className="mx-auto max-w-xl px-4 pt-[16vh]">
      <h1 className="text-2xl font-semibold">Code review assistant</h1>
      <p className="mt-2 mb-8 text-muted">
        See what was reviewed in your pull requests, what was found, and tell the assistant when it is
        wrong.
      </p>
      <Suspense fallback={<Loading label="Loading sign-in options" />}>
        <SignIn />
      </Suspense>
    </main>
  );
}

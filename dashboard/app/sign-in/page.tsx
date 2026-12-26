import type { Metadata } from "next";

import { SignInForm } from "./form";

export const metadata: Metadata = { title: "Sign in" };

export default function SignIn() {
  return (
    <main className="narrow sign-in">
      <h1>ForgeZ</h1>
      <p>Sign in with your operator token to see and approve the factory&apos;s work.</p>
      <SignInForm />
    </main>
  );
}

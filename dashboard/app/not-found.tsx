import Link from "next/link";

export default function NotFound() {
  return (
    <main className="narrow">
      <h1>Nothing here</h1>
      <p>There is no such project or task, or its number is wrong.</p>
      <Link className="button main" href="/">
        Go to your projects
      </Link>
    </main>
  );
}

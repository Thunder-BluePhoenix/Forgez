import { Refused, Unreachable, version } from "@/lib/controller";

export async function GET(_: Request, { params }: { params: Promise<{ project: string }> }) {
  const { project } = await params;
  try {
    return new Response(await version(project));
  } catch (error) {
    if (error instanceof Refused) return new Response(null, { status: error.status });
    if (error instanceof Unreachable) return new Response(null, { status: 503 });
    throw error;
  }
}

import { Skeleton } from "@/components/ui/skeleton";

/** Route-level loading state: the page outline, without invented numbers. */
export default function Loading() {
  return (
    <div className="space-y-10" aria-busy="true">
      <p className="sr-only" role="status">
        Loading
      </p>
      <div className="space-y-3">
        <Skeleton className="h-8 w-72" />
        <Skeleton className="h-4 w-full max-w-2xl" />
        <Skeleton className="h-4 w-2/3 max-w-xl" />
      </div>
      <div className="grid gap-px border-y border-line py-4 lg:grid-cols-5">
        {Array.from({ length: 5 }, (_, i) => (
          <div key={i} className="space-y-2 py-2 lg:px-4">
            <Skeleton className="h-4 w-32" />
            <Skeleton className="h-3 w-44" />
          </div>
        ))}
      </div>
      <div className="rounded-sm border border-line bg-surface p-6">
        <Skeleton className="h-6 w-48" />
        <Skeleton className="mt-6 h-72 w-full" />
      </div>
    </div>
  );
}

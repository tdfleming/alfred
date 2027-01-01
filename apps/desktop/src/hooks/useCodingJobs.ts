import { useCallback, useMemo, useState, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { CodingActions, CodingJobRecord } from "../lib/types";

/** Coding agent jobs and the active project. The setters are for live updates. */
export function useCodingJobs(
  clientRef: RefObject<AlfredClient | null>,
  setLastError: (message: string | null) => void,
) {
  const [codingJobs, setCodingJobs] = useState<CodingJobRecord[]>([]);
  const [activeProject, setActiveProject] = useState<string | null>(null);

  const refreshCodingJobs = useCallback(async (limit = 30) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getCodingJobs(limit);
      setCodingJobs(res.jobs);
      setActiveProject(res.active_project);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [clientRef, setLastError]);

  const cancelCodingJob = useCallback(async (jobId: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.cancelCodingJob(jobId);
    setCodingJobs((prev) => {
      const idx = prev.findIndex((item) => item.id === res.job.id);
      if (idx === -1) return [res.job, ...prev];
      const next = [...prev];
      next[idx] = res.job;
      return next;
    });
  }, [clientRef, setLastError]);

  const openCodingJobInRex = useCallback(async (jobId: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.openCodingJobInRex(jobId);
    if (res.job) {
      const updatedJob = res.job;
      setCodingJobs((prev) => {
        const idx = prev.findIndex((item) => item.id === updatedJob.id);
        if (idx === -1) return [updatedJob, ...prev];
        const next = [...prev];
        next[idx] = updatedJob;
        return next;
      });
    }
  }, [clientRef, setLastError]);

  const codingActions = useMemo<CodingActions>(() => {
    const client = () => {
      if (!clientRef.current?.hasValidToken) {
        throw new Error("Alfred is not connected yet.");
      }
      return clientRef.current;
    };
    const change = async (...args: Parameters<AlfredClient["changeCodingJob"]>) => {
      const { job } = await client().changeCodingJob(...args);
      setCodingJobs((prev) => prev.map((item) => (item.id === job.id ? job : item)));
    };
    return {
      review: async (jobId) => client().getCodingReview(jobId),
      checkAgain: (jobId) => change(jobId, "check"),
      sendBack: (jobId, prompt) => change(jobId, "send-back", { prompt }),
      use: (jobId, snapshot) => change(jobId, "use", { snapshot }),
      discard: (jobId) => change(jobId, "discard"),
      answer: async (jobId, answer) => {
        await client().answerCodingAgent(jobId, answer);
      },
      projects: async () => (await client().getCodingProjects()).projects,
    };
  }, [clientRef]);

  return {
    codingActions,
    codingJobs,
    activeProject,
    setCodingJobs,
    setActiveProject,
    refreshCodingJobs,
    cancelCodingJob,
    openCodingJobInRex,
  };
}

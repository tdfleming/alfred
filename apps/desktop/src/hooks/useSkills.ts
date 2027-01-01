import { useMemo, useState, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { SkillActions, SkillInfo } from "../lib/types";

/** The skills Alfred can use. Actions report failures by throwing. */
export function useSkills(clientRef: RefObject<AlfredClient | null>): {
  skills: SkillInfo[];
  skillActions: SkillActions;
} {
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const skillActions = useMemo<SkillActions>(() => {
    const client = () => {
      if (!clientRef.current?.hasValidToken) {
        throw new Error("Alfred is not connected yet.");
      }
      return clientRef.current;
    };
    return {
      refresh: async () => setSkills((await client().getSkills()).skills),
      review: async (id) => client().reviewSkill(id),
      setOn: async (id, on, digest) => {
        setSkills((await client().setSkillOn(id, on, digest)).skills);
      },
      add: async () => {
        const result = await client().addSkill();
        setSkills(result.skills);
        return result.added;
      },
      reveal: async (id) => {
        await client().revealSkill(id);
      },
    };
  }, [clientRef]);
  return { skills, skillActions };
}

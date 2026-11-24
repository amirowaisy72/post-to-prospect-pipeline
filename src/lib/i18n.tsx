/**
 * The ONE translation layer. The UI has exactly two languages:
 * English (default) and Chinese. English text is the key, so adding a
 * call to the translate function in a component is enough; the Chinese table lives in
 * i18n-zh.ts. A missing Chinese entry falls back to English (never a
 * blank). `{name}` placeholders are filled from the second argument.
 * The choice is remembered in this browser only.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { translateAgentText } from "./i18n-agent";
import { ZH } from "./i18n-zh";

export type Lang = "en" | "zh";
export const LANGS: { value: Lang; label: string }[] = [
  { value: "en", label: "English" },
  { value: "zh", label: "中文" },
];

const STORAGE_KEY = "leadhunter:lang";
let currentLang: Lang = "en";

export type Vars = Record<string, string | number>;

/** Translate outside React (store toasts, helpers). */
export function translate(key: string, vars?: Vars, lang: Lang = currentLang): string {
  let out = lang === "zh" ? (ZH[key] ?? key) : key;
  if (vars) for (const [k, v] of Object.entries(vars)) out = out.split(`{${k}}`).join(String(v));
  return out;
}

function readStored(): Lang {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === "zh" ? "zh" : "en";
  } catch {
    return "en";
  }
}

interface LangValue {
  lang: Lang;
  setLang: (l: Lang) => void;
  t: (key: string, vars?: Vars) => string;
}

const LangContext = createContext<LangValue>({
  lang: "en",
  setLang: () => {},
  t: (key, vars) => translate(key, vars, "en"),
});

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>("en");
  useEffect(() => {
    const stored = readStored();
    currentLang = stored;
    setLangState(stored);
  }, []);
  useEffect(() => {
    if (typeof document !== "undefined") document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  }, [lang]);
  const setLang = useCallback((l: Lang) => {
    currentLang = l;
    setLangState(l);
    try {
      window.localStorage.setItem(STORAGE_KEY, l);
    } catch {
      /* storage may be blocked: the choice then lasts for this visit only */
    }
  }, []);
  const value = useMemo<LangValue>(
    () => ({ lang, setLang, t: (key, vars) => translate(key, vars, lang) }),
    [lang, setLang],
  );
  return <LangContext.Provider value={value}>{children}</LangContext.Provider>;
}

export const useLang = () => useContext(LangContext);
/** In a component: `const t = useT()`, then call t with the English text. */
export const useT = () => useContext(LangContext).t;

export { translateAgentText } from "./i18n-agent";
/** Translate a sentence written by the agent (timeline line, problem text). English stays as is. */
export const tAgent = (text: string): string => translateAgentText(text, currentLang);

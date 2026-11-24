import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { LANGS, LanguageProvider, translate, useLang, useT } from "@/lib/i18n";

function Probe() {
  const t = useT();
  const { lang, setLang } = useLang();
  return (
    <div>
      <p data-testid="text">{t("Save instructions")}</p>
      <p data-testid="count">{t("{n} unread", { n: 2 })}</p>
      <p data-testid="lang">{lang}</p>
      <button onClick={() => setLang("zh")}>to-zh</button>
      <button onClick={() => setLang("en")}>to-en</button>
    </div>
  );
}

describe("language switch", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("offers exactly English and Chinese", () => {
    expect(LANGS.map((l) => l.value)).toEqual(["en", "zh"]);
  });

  it("defaults to English, switches to Chinese, and remembers the choice on this device", async () => {
    const first = render(
      <LanguageProvider>
        <Probe />
      </LanguageProvider>,
    );
    expect(screen.getByTestId("text")).toHaveTextContent("Save instructions");
    fireEvent.click(screen.getByText("to-zh"));
    expect(screen.getByTestId("text")).toHaveTextContent("保存指令");
    expect(screen.getByTestId("count")).toHaveTextContent("2 条未读");
    expect(window.localStorage.getItem("leadhunter:lang")).toBe("zh");
    expect(translate("Inbox")).toBe("收件箱"); // the layer also works outside React (toasts)
    first.unmount();

    // a new visit starts in Chinese
    render(
      <LanguageProvider>
        <Probe />
      </LanguageProvider>,
    );
    expect(await screen.findByText("保存指令")).toBeInTheDocument();
    fireEvent.click(screen.getByText("to-en"));
    expect(screen.getByTestId("text")).toHaveTextContent("Save instructions");
    expect(translate("Inbox")).toBe("Inbox");
  });
});

export {};

function getElement<T extends Element>(selector: string): T {
  const element = document.querySelector<T>(selector);
  if (!element) throw new Error(`Required page element not found: ${selector}`);
  return element;
}

type PhaseResponse = {
  next_url: string | null;
  study_terminated?: boolean;
  termination_url?: string;
  departure_status?: "left" | "partner_left";
  error?: string;
};

const page = getElement<HTMLElement>("#study-phase");
const pollError = getElement<HTMLParagraphElement>("#study-phase-poll-error");
const form = document.querySelector<HTMLFormElement>("#study-phase-form");
const phaseId = page.dataset.phaseId;
const stage = page.dataset.stage;
const controller = new AbortController();
let stopped = false;
let timer: number | undefined;

// Use the same decorative animation and pause control as matching/readiness.
if (!form) {
  const ring = getElement<HTMLDivElement>("#study-phase-ring");
  const motionToggle = getElement<HTMLButtonElement>("#study-phase-motion-toggle");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let animationPaused = false;

  function updateWaitingAnimation(): void {
    ring.classList.toggle("matching-ring--animated", !animationPaused && !reducedMotion.matches);
    motionToggle.hidden = reducedMotion.matches;
    motionToggle.disabled = reducedMotion.matches;
    motionToggle.setAttribute("aria-pressed", String(animationPaused));
    motionToggle.textContent = animationPaused ? "Resume animation" : "Pause animation";
  }

  motionToggle.addEventListener("click", () => {
    animationPaused = !animationPaused;
    updateWaitingAnimation();
  });
  reducedMotion.addEventListener("change", updateWaitingAnimation);
  updateWaitingAnimation();
}

function stopPolling(): void {
  stopped = true;
  window.clearTimeout(timer);
  controller.abort();
}

function navigate(target: string): void {
  stopPolling();
  window.location.replace(target);
}

function showError(message: string): void {
  // Keep the server-rendered form error separate from transient connection errors.
  pollError.textContent = message;
  pollError.hidden = false;
}

window.addEventListener("pagehide", stopPolling);
// Avoid automatic navigation destroying a console helper during a phase boundary.
window.addEventListener("study-test-takeover", (event) => {
  stopPolling();
  form?.querySelectorAll<HTMLButtonElement | HTMLSelectElement | HTMLInputElement>('button, select, input[type="radio"]')
    .forEach((control) => { control.disabled = true; });
  event.preventDefault();
});
form?.addEventListener("submit", () => {
  // Preserve native required-field validation and same-route POST submission.
  stopPolling();
  const submitButton = form.querySelector<HTMLButtonElement>('button[type="submit"]');
  if (submitButton) submitButton.disabled = true;
});

async function pollPhase(): Promise<void> {
  if (stopped) return;
  try {
    if (!phaseId || (stage !== "announcement" && stage !== "attention_check")) {
      stopPolling();
      showError("Could not check the study status. Please refresh this page.");
      return;
    }
    const query = new URLSearchParams({ phase_id: phaseId, stage });
    const response = await fetch(`/api/study-phase?${query}`, {
      cache: "no-store",
      signal: controller.signal,
    });
    const data = await response.json() as PhaseResponse;
    if (stopped) return;
    if (data.study_terminated === true) {
      // The shared terminal route handles both departing and remaining participants.
      navigate("/study-ended");
      return;
    }
    if (!response.ok) {
      throw new Error(typeof data.error === "string" ? data.error : "Could not check the study status. Please refresh this page.");
    }
    if (data.next_url !== null) {
      // Exact local paths only; the server decides when a page or stage is stale.
      if (data.next_url === "/study-phase" || data.next_url === "/dialogue" || data.next_url === "/feedback" || data.next_url === "/study-ended") {
        navigate(data.next_url);
        return;
      }
      throw new Error("Could not open the next step. Please refresh this page.");
    }
    pollError.textContent = "";
    pollError.hidden = true;
  } catch (error) {
    if (stopped) return;
    showError(error instanceof TypeError
      ? "Could not connect. Retrying automatically; please keep this page open."
      : error instanceof Error ? error.message : "Could not check the study status. Please refresh this page.");
  } finally {
    if (!stopped) timer = window.setTimeout(() => void pollPhase(), 1000);
  }
}

// Poll unsubmitted pages too, without refreshing or discarding a city selection
// until the server explicitly advances the current stage.
void pollPhase();
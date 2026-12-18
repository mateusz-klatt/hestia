/* eslint-disable @typescript-eslint/no-unnecessary-type-parameters */
/** Test-only DOM helpers (imported by *.test.ts only; tree-shaken from the app build). They throw on
 *  a missing element so a test fails loudly instead of leaning on a `!` non-null assertion. The caller
 *  supplies the element type explicitly (e.g. `q<HTMLInputElement>(...)`), so the generic is by design. */

export function q<T extends Element>(root: ParentNode, selector: string): T {
  const el = root.querySelector<T>(selector);
  if (el === null) throw new Error(`missing element: ${selector}`);
  return el;
}

export function qa<T extends Element>(root: ParentNode, selector: string): T[] {
  return [...root.querySelectorAll<T>(selector)];
}

export function nth<T extends Element>(root: ParentNode, selector: string, index: number): T {
  const el = qa<T>(root, selector)[index];
  if (el === undefined) throw new Error(`missing element: ${selector}[${String(index)}]`);
  return el;
}

type LabelledControl = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement | HTMLButtonElement;

/** A control's accessible name from `aria-label`, its `<label>`s or a button's own text. A placeholder
 *  or title is deliberately not accepted. The control must share a tree with its labels. */
export function accessibleName(control: LabelledControl): string {
  const aria = control.getAttribute("aria-label")?.trim() ?? "";
  if (aria !== "") return aria;
  const captions = [...(control.labels ?? [])].map((label) => {
    const copy = label.cloneNode(true) as HTMLLabelElement;
    for (const nested of copy.querySelectorAll("input, select, textarea, button")) nested.remove();
    return copy.textContent.trim();
  });
  if (control instanceof HTMLButtonElement) captions.push(control.textContent.trim());
  return captions.filter((caption) => caption !== "").join(" ");
}

/** The controls under `root` with no accessible name; a lone symbol such as "×" does not count as one. */
export function unnamedControls(root: ParentNode): string[] {
  return qa<LabelledControl>(root, "input, select, textarea, button")
    .filter((control) => !/[\p{L}\p{N}]/u.test(accessibleName(control)))
    .map((control) => (control.cloneNode(false) as Element).outerHTML);
}

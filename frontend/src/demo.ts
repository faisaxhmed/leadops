/** Whether this page is served by the offline demonstration server, which marks its copy
 * of index.html with <meta name="leadops-mode" content="demo">. A normal build never has
 * the marker, so nothing demo-specific appears outside the demonstration. */
export function isDemo(): boolean {
  return document.querySelector('meta[name="leadops-mode"]')?.getAttribute("content") === "demo";
}

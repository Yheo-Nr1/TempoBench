// Enhance long tables locally. The complete result stays readable without JS.
(function () {
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  document.querySelectorAll("table.data-table").forEach(function (table) {
    const body = table.tBodies[0];
    if (!body || body.rows.length < 8) return;
    const rows = Array.from(body.rows);
    const wrapper = table.parentElement;
    const section = table.closest("section");
    const heading = section && section.querySelector("h2");
    const toolbar = document.createElement("div");
    toolbar.className = "table-tools";
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "Filter rows";
    input.setAttribute("aria-label", "Filter " + (heading ? heading.textContent : "table") + " rows");
    const count = document.createElement("span");
    count.setAttribute("role", "status");
    count.textContent = rows.length + " rows";
    toolbar.append(input, count);
    wrapper.before(toolbar);

    let index;
    input.addEventListener("input", function () {
      // Index only on first use, including for tables in collapsed details.
      if (!index) index = rows.map(row =>
        Array.from(row.cells, cell => cell.textContent.toLowerCase()).join(" ")
      );
      const terms = input.value.toLowerCase().trim().split(/\s+/);
      let visible = 0;
      rows.forEach(function (row, i) {
        row.hidden = !terms.every(term => index[i].includes(term));
        if (!row.hidden) visible++;
      });
      count.textContent = visible + " of " + rows.length + " rows";
      wrapper.scrollTop = 0;
    });

    // A third activation restores the original grid or verdict order.
    const headers = Array.from(table.tHead.rows[0].cells);
    headers.forEach(function (header, column) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = header.textContent;
      button.title = "Sort by " + header.textContent;
      header.replaceChildren(button);
      button.addEventListener("click", function () {
        const previous = header.getAttribute("aria-sort");
        headers.forEach(h => h.removeAttribute("aria-sort"));
        const ordered = rows.slice();
        if (previous !== "descending") {
          const direction = previous === "ascending" ? -1 : 1;
          header.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
          const values = new Map(rows.map(function (row) {
            const cell = row.cells[column];
            if (cell.querySelector(".na")) return [row, null];
            const value = Number(cell.dataset.value);
            return [row, Number.isFinite(value) ? value : cell.textContent.trim()];
          }));
          ordered.sort(function (a, b) {
            const x = values.get(a), y = values.get(b);
            if (x === null || y === null) return (x === null) - (y === null);
            const numeric = typeof x === "number" && typeof y === "number";
            return direction * (numeric ? x - y : collator.compare(x, y));
          });
        }
        const fragment = document.createDocumentFragment();
        ordered.forEach(row => fragment.append(row));
        body.replaceChildren(fragment);
        wrapper.scrollTop = 0;
      });
    });
  });
})();

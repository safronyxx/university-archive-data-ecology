function prepareCanvas(canvas, height = 250) {
    const ratio = window.devicePixelRatio || 1;
    const width = canvas.clientWidth || 600;
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    const context = canvas.getContext("2d");
    context.scale(ratio, ratio);
    return { context, width, height };
}

function drawBarChart(canvasId, values) {
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;
    const entries = Object.entries(values || {}).sort((a, b) => b[1] - a[1]);
    const { context: ctx, width, height } = prepareCanvas(canvas);
    const plotTop = 18;
    const plotBottom = height - 42;
    const plotHeight = plotBottom - plotTop;
    const maxValue = Math.max(...entries.map(([, value]) => Number(value)), 0);

    ctx.clearRect(0, 0, width, height);
    ctx.font = "12px system-ui, sans-serif";
    ctx.fillStyle = "#64748b";
    ctx.strokeStyle = "#e2e8f0";
    ctx.beginPath();
    ctx.moveTo(32, plotTop);
    ctx.lineTo(32, plotBottom);
    ctx.lineTo(width - 8, plotBottom);
    ctx.stroke();
    if (!entries.length || maxValue <= 0) {
        ctx.fillText("Нет данных", 42, 42);
        return;
    }

    const slot = (width - 48) / entries.length;
    entries.forEach(([label, rawValue], index) => {
        const value = Number(rawValue);
        const barHeight = (value / maxValue) * (plotHeight - 8);
        const x = 40 + index * slot + slot * 0.14;
        const barWidth = Math.max(8, slot * 0.68);
        ctx.fillStyle = "#2563eb";
        ctx.fillRect(x, plotBottom - barHeight, barWidth, barHeight);
        ctx.fillStyle = "#475569";
        ctx.textAlign = "center";
        const shortLabel = String(label).length > 13 ? `${String(label).slice(0, 12)}…` : String(label);
        ctx.fillText(shortLabel, x + barWidth / 2, height - 20);
        ctx.fillText(value.toFixed(1), x + barWidth / 2, Math.max(plotTop + 12, plotBottom - barHeight - 5));
    });
    ctx.textAlign = "start";
}

function drawTrend(canvasId, history, field, color, formatValue) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || !history || history.length < 2) return;
    const { context: ctx, width, height } = prepareCanvas(canvas);
    const points = history.map((entry) => ({
        date: entry.snapshot_date,
        value: Number(entry[field])
    })).filter((point) => point.date && Number.isFinite(point.value));
    if (points.length < 2) {
        ctx.clearRect(0, 0, width, height);
        ctx.fillStyle = "#64748b";
        ctx.font = "12px system-ui, sans-serif";
        ctx.fillText("Недостаточно данных для динамики", 12, 24);
        return;
    }
    const values = points.map((point) => point.value);
    const minValue = Math.min(...values);
    const maxValue = Math.max(...values);
    const range = maxValue - minValue || 1;
    const left = 54;
    const right = width - 18;
    const top = 20;
    const bottom = height - 40;
    const yFor = (value) => bottom - ((value - minValue) / range) * (bottom - top);
    const xFor = (index) => left + index * (right - left) / (points.length - 1);

    ctx.clearRect(0, 0, width, height);
    ctx.font = "12px system-ui, sans-serif";
    ctx.fillStyle = "#64748b";
    ctx.strokeStyle = "#e2e8f0";
    ctx.beginPath();
    ctx.moveTo(left, top);
    ctx.lineTo(left, bottom);
    ctx.lineTo(right, bottom);
    ctx.stroke();
    ctx.fillText(formatValue(maxValue), 2, top + 4);
    ctx.fillText(formatValue(minValue), 2, bottom);
    ctx.fillText(points[0].date, left, height - 12);
    const lastDate = points[points.length - 1].date;
    const dateWidth = ctx.measureText(lastDate).width;
    ctx.fillText(lastDate, right - dateWidth, height - 12);

    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    points.forEach((point, index) => {
        const x = xFor(index);
        const y = yFor(point.value);
        if (index === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
    });
    ctx.stroke();
    points.forEach((point, index) => {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(xFor(index), yFor(point.value), 3, 0, Math.PI * 2);
        ctx.fill();
    });
}

document.addEventListener("DOMContentLoaded", () => {
    const menuButton = document.querySelector(".menu-toggle");
    const menu = document.querySelector(".app-menu");
    const overlay = document.querySelector(".menu-overlay");
    const setMenuOpen = (isOpen) => {
        menuButton.setAttribute("aria-expanded", String(isOpen));
        menuButton.setAttribute("aria-label", isOpen ? "Закрыть меню" : "Открыть меню");
        menu.classList.toggle("is-open", isOpen);
        overlay.classList.toggle("is-visible", isOpen);
        overlay.setAttribute("aria-hidden", String(!isOpen));
        document.body.classList.toggle("menu-open", isOpen);
    };

    if (menuButton && menu && overlay) {
        menuButton.addEventListener("click", () => {
            setMenuOpen(menuButton.getAttribute("aria-expanded") !== "true");
        });
        overlay.addEventListener("click", () => setMenuOpen(false));
        menu.addEventListener("click", (event) => {
            if (event.target.closest("a")) setMenuOpen(false);
        });
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && menuButton.getAttribute("aria-expanded") === "true") {
                setMenuOpen(false);
                menuButton.focus();
            }
        });
    }

    drawBarChart("typeChart", window.archiveByType);
    drawBarChart("categoryChart", window.archiveByCategory);
    drawBarChart("ownerChart", window.archiveByOwner);
    const history = window.archiveHistory || [];
    drawTrend("ecologyTrend", history, "ecology_index", "#16a34a", (value) => `${(value * 100).toFixed(0)}%`);
    drawTrend("volumeTrend", history, "total_size", "#2563eb", (value) => `${(value / 1024 / 1024).toFixed(0)} МБ`);
});

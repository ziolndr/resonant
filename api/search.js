const VERTICAL = {"slug":"resonant","name":"RESONANT","types":["real_estate_listing","real_estate","property","listing"],"sources":["real-estate","real_estate","property","commerce"]};

function clean(value) {
  return String(value ?? "").trim().toLowerCase();
}

function resultType(row) {
  return clean(
    row?.type ||
    row?.object_type ||
    row?.format ||
    row?.record_type ||
    row?.metadata?.type
  );
}

function resultSource(row) {
  return clean(
    row?.source ||
    row?.provider ||
    row?.source_name ||
    row?.metadata?.source
  );
}

function matches(row) {
  const type = resultType(row);
  const source = resultSource(row);

  if (VERTICAL.types.some(value => type === clean(value))) {
    return true;
  }

  return VERTICAL.sources.some(value => {
    const wanted = clean(value);
    return source === wanted || source.includes(wanted);
  });
}

async function readJson(response) {
  const text = await response.text();

  try {
    return JSON.parse(text);
  } catch (_) {
    throw new Error(
      `Backend returned non-JSON (${response.status}): ` +
      text.slice(0, 400)
    );
  }
}

export default async function handler(request, response) {
  if (request.method !== "POST") {
    response.status(405).json({
      error: "POST required",
      vertical: VERTICAL.slug
    });
    return;
  }

  const body =
    typeof request.body === "string"
      ? JSON.parse(request.body || "{}")
      : (request.body || {});

  const text = String(
    body.text || body.query || body.q || ""
  ).trim();

  if (!text) {
    response.status(400).json({
      error: "text is required",
      vertical: VERTICAL.slug
    });
    return;
  }

  const requested = Math.max(
    1,
    Math.min(
      100,
      Number(body.k || body.limit || body.top_k || 24)
    )
  );

  const requestedOffset = Math.max(
    0,
    Number(body.offset || 0)
  );

  const backend = (
    process.env.SUMMON_BACKEND_URL ||
    "https://summon.actualgeneralintelligence.com"
  ).replace(/\/$/, "");

  const output = [];
  let rawOffset = 0;
  let fieldCount = 0;
  let elapsedMs = 0;
  let exhausted = false;

  for (let page = 0; page < 14; page += 1) {
    const upstream = await fetch(
      `${backend}/field/v1/search`,
      {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "accept": "application/json"
        },
        body: JSON.stringify({
          text,
          k: 200,
          offset: rawOffset
        })
      }
    );

    const data = await readJson(upstream);

    if (!upstream.ok) {
      response.status(upstream.status).json({
        error: "universal search failed",
        detail: data,
        vertical: VERTICAL.slug
      });
      return;
    }

    const rows =
      data.results ||
      data.matches ||
      data.items ||
      [];

    fieldCount = Number(
      data.field_count ||
      data.count_total ||
      fieldCount ||
      0
    );

    elapsedMs += Number(data.elapsed_ms || 0);

    if (!Array.isArray(rows) || rows.length === 0) {
      exhausted = true;
      break;
    }

    for (const row of rows) {
      if (!matches(row)) continue;

      if (output.length < requestedOffset) {
        output.push({ __skip: true });
        continue;
      }

      output.push(row);

      const visible = output.filter(
        item => !item.__skip
      ).length;

      if (visible >= requested) break;
    }

    const visible = output.filter(
      item => !item.__skip
    ).length;

    if (visible >= requested) break;

    rawOffset += rows.length;

    if (rows.length < 200) {
      exhausted = true;
      break;
    }
  }

  const selected = output
    .filter(item => !item.__skip)
    .slice(0, requested);

  response.setHeader("cache-control", "no-store");
  response.status(200).json({
    query: text,
    vertical: VERTICAL.slug,
    product: VERTICAL.name,
    count: selected.length,
    field_count: fieldCount,
    elapsed_ms: elapsedMs,
    exhausted,
    results: selected
  });
}

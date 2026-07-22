const VERTICAL = {"slug":"resonant","name":"RESONANT","domain":"resonant.actualgeneralintelligence.com","types":["real_estate_listing","real_estate","property","listing"],"sources":["real-estate","real_estate","property","commerce"],"renderer":"resonant-listing-v1"};

export default async function handler(request, response) {
  if (!["GET", "HEAD"].includes(request.method)) {
    response.status(405).json({ error: "GET required" });
    return;
  }

  const backend = (
    process.env.SUMMON_BACKEND_URL ||
    "https://summon.actualgeneralintelligence.com"
  ).replace(/\/$/, "");

  const upstream = await fetch(
    `${backend}/field/v1/manifest`,
    { headers: { accept: "application/json" } }
  );

  const universal = await upstream.json();

  if (!upstream.ok) {
    response.status(upstream.status).json({
      error: "universal manifest failed",
      detail: universal,
      vertical: VERTICAL.slug
    });
    return;
  }

  const sourceRows = universal.sources || {};
  let admittedCount = 0;
  let admittedUnits = 0;
  const matchedSources = [];

  for (const [source, row] of Object.entries(sourceRows)) {
    const normalized = source.toLowerCase();

    if (!VERTICAL.sources.some(
      wanted => normalized.includes(
        String(wanted).toLowerCase()
      )
    )) {
      continue;
    }

    matchedSources.push(source);
    admittedCount += Number(row?.count || 0);
    admittedUnits += Number(row?.units || 0);
  }

  response.setHeader("cache-control", "no-store");
  response.status(200).json({
    ok: true,
    schema_version: 1,
    vertical: VERTICAL.slug,
    product: VERTICAL.name,
    domain: VERTICAL.domain,
    renderer: VERTICAL.renderer,
    types: VERTICAL.types,
    source_names: VERTICAL.sources,
    admitted_count: admittedCount,
    admitted_units: admittedUnits,
    matched_sources: matchedSources,
    universal_count: Number(universal.count || 0),
    universal_units: Number(universal.units || 0),
    dimensions: Number(
      universal.dim ||
      universal.dimensions ||
      72
    ),
    use_freq: universal.use_freq !== false
  });
}

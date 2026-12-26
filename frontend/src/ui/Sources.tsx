const SOURCES: [string, [string, string][]][] = [
  ["Flight data from ", [["adsb.fi", "https://adsb.fi"], ["adsb.lol", "https://adsb.lol"], ["OpenSky Network", "https://opensky-network.org"]]],
  ["Routes and aircraft from ", [["adsbdb", "https://www.adsbdb.com"], ["hexdb.io", "https://hexdb.io"]]],
  ["Weather from ", [["Open-Meteo", "https://open-meteo.com"]]],
];
/** Names the open projects the data comes from. adsb.fi asks for it, and the others deserve it. */
export function Sources() {
  return <p className="sources">{SOURCES.map(([what, from]) => <span key={what}>{what}{from.map(([name, url], i) => <span key={url}>{i ? (i === from.length - 1 ? " and " : ", ") : ""}<a href={url} target="_blank" rel="noreferrer">{name}</a></span>)}. </span>)}</p>;
}

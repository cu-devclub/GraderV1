// PUBLIC_URL is "" in prod and "/test" in the testing build.
export const BASE_PATH = process.env.PUBLIC_URL || '';

// Only for full page loads (window.location, plain <a href>).
// navigate(), <Link> and <Navigate> already apply the router basename.
export const withBase = (path) => BASE_PATH + path;

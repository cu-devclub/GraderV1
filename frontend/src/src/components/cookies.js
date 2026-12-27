import Cookies from 'js-cookie';
import { BASE_PATH } from './basePath';

// Prod (/) and test (/test) share one hostname, so scope cookies to the base path.
export default Cookies.withAttributes({ path: BASE_PATH || '/' });

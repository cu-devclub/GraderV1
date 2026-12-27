import Cookies from './cookies';

export const usePerm = () => {
    return Cookies.get("role") === "2"
};
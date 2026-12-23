import next from "eslint-config-next/core-web-vitals";
import typescript from "eslint-config-next/typescript";

const config = [...next, ...typescript, {
  rules: {
    // A full page load on sign-in and sign-out drops all data held for the previous user.
    "@next/next/no-location-assign-relative-destination": "off",
  },
}, { ignores: [".next/**", "next-env.d.ts"] }];
export default config;

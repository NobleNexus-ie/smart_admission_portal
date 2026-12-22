export interface PhoneCountry {
  iso: string;
  name: string;
  dialCode: string;
  demonyms: string[];
  minLength: number;
  maxLength: number;
  groups: number[];
  trunkZero?: boolean;
  placeholder: string;
}

export const PHONE_COUNTRIES: PhoneCountry[] = [
  {
    iso: 'IN',
    name: 'India',
    dialCode: '91',
    demonyms: ['Indian', 'Bharat', 'Republic of India'],
    minLength: 10,
    maxLength: 10,
    groups: [5, 5],
    trunkZero: true,
    placeholder: '98765 43210',
  },
  {
    iso: 'US',
    name: 'United States',
    dialCode: '1',
    demonyms: ['American', 'USA', 'United States of America'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 4],
    placeholder: '415 555 2671',
  },
  {
    iso: 'GB',
    name: 'United Kingdom',
    dialCode: '44',
    demonyms: ['British', 'UK', 'English', 'Scottish', 'Welsh'],
    minLength: 10,
    maxLength: 10,
    groups: [4, 6],
    trunkZero: true,
    placeholder: '7400 123456',
  },
  {
    iso: 'AE',
    name: 'United Arab Emirates',
    dialCode: '971',
    demonyms: ['Emirati', 'UAE'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '50 123 4567',
  },
  {
    iso: 'SG',
    name: 'Singapore',
    dialCode: '65',
    demonyms: ['Singaporean'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '9123 4567',
  },
  {
    iso: 'AU',
    name: 'Australia',
    dialCode: '61',
    demonyms: ['Australian', 'Aussie'],
    minLength: 9,
    maxLength: 9,
    groups: [3, 3, 3],
    trunkZero: true,
    placeholder: '412 345 678',
  },
  {
    iso: 'CA',
    name: 'Canada',
    dialCode: '1',
    demonyms: ['Canadian'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 4],
    placeholder: '416 555 0199',
  },
  {
    iso: 'MY',
    name: 'Malaysia',
    dialCode: '60',
    demonyms: ['Malaysian'],
    minLength: 9,
    maxLength: 10,
    groups: [2, 4, 4],
    trunkZero: true,
    placeholder: '12 3456 7890',
  },
  {
    iso: 'SA',
    name: 'Saudi Arabia',
    dialCode: '966',
    demonyms: ['Saudi', 'Saudi Arabian'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '50 123 4567',
  },
  {
    iso: 'QA',
    name: 'Qatar',
    dialCode: '974',
    demonyms: ['Qatari'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '3312 3456',
  },
  {
    iso: 'OM',
    name: 'Oman',
    dialCode: '968',
    demonyms: ['Omani'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '9123 4567',
  },
  {
    iso: 'KW',
    name: 'Kuwait',
    dialCode: '965',
    demonyms: ['Kuwaiti'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '5012 3456',
  },
  {
    iso: 'BH',
    name: 'Bahrain',
    dialCode: '973',
    demonyms: ['Bahraini'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '3612 3456',
  },
  {
    iso: 'DE',
    name: 'Germany',
    dialCode: '49',
    demonyms: ['German', 'Deutschland'],
    minLength: 10,
    maxLength: 11,
    groups: [3, 4, 4],
    trunkZero: true,
    placeholder: '151 2345 6789',
  },
  {
    iso: 'FR',
    name: 'France',
    dialCode: '33',
    demonyms: ['French'],
    minLength: 9,
    maxLength: 9,
    groups: [1, 2, 2, 2, 2],
    trunkZero: true,
    placeholder: '6 12 34 56 78',
  },
  {
    iso: 'RU',
    name: 'Russia',
    dialCode: '7',
    demonyms: ['Russian', 'Russia', 'Russian Federation'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 2, 2],
    placeholder: '912 345 67 89',
  },
  {
    iso: 'NL',
    name: 'Netherlands',
    dialCode: '31',
    demonyms: ['Dutch'],
    minLength: 9,
    maxLength: 9,
    groups: [1, 4, 4],
    trunkZero: true,
    placeholder: '6 1234 5678',
  },
  {
    iso: 'IE',
    name: 'Ireland',
    dialCode: '353',
    demonyms: ['Irish', 'Republic of Ireland'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '87 123 4567',
  },
  {
    iso: 'NZ',
    name: 'New Zealand',
    dialCode: '64',
    demonyms: ['New Zealander', 'Kiwi'],
    minLength: 8,
    maxLength: 10,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '21 123 4567',
  },
  {
    iso: 'JP',
    name: 'Japan',
    dialCode: '81',
    demonyms: ['Japanese'],
    minLength: 10,
    maxLength: 10,
    groups: [2, 4, 4],
    trunkZero: true,
    placeholder: '90 1234 5678',
  },
  {
    iso: 'KR',
    name: 'South Korea',
    dialCode: '82',
    demonyms: ['South Korean', 'Korean', 'Korea'],
    minLength: 9,
    maxLength: 10,
    groups: [2, 4, 4],
    trunkZero: true,
    placeholder: '10 1234 5678',
  },
  {
    iso: 'CN',
    name: 'China',
    dialCode: '86',
    demonyms: ['Chinese', 'PRC'],
    minLength: 11,
    maxLength: 11,
    groups: [3, 4, 4],
    placeholder: '138 0013 8000',
  },
  {
    iso: 'HK',
    name: 'Hong Kong',
    dialCode: '852',
    demonyms: ['Hong Konger', 'Hongkonger', 'Hong Kongese'],
    minLength: 8,
    maxLength: 8,
    groups: [4, 4],
    placeholder: '9123 4567',
  },
  {
    iso: 'NP',
    name: 'Nepal',
    dialCode: '977',
    demonyms: ['Nepali', 'Nepalese'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 4],
    trunkZero: true,
    placeholder: '984 123 4567',
  },
  {
    iso: 'LK',
    name: 'Sri Lanka',
    dialCode: '94',
    demonyms: ['Sri Lankan'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '71 234 5678',
  },
  {
    iso: 'BD',
    name: 'Bangladesh',
    dialCode: '880',
    demonyms: ['Bangladeshi'],
    minLength: 10,
    maxLength: 10,
    groups: [4, 6],
    trunkZero: true,
    placeholder: '1712 345678',
  },
  {
    iso: 'PK',
    name: 'Pakistan',
    dialCode: '92',
    demonyms: ['Pakistani'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 7],
    trunkZero: true,
    placeholder: '300 1234567',
  },
  {
    iso: 'ZA',
    name: 'South Africa',
    dialCode: '27',
    demonyms: ['South African'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '82 123 4567',
  },
  {
    iso: 'NG',
    name: 'Nigeria',
    dialCode: '234',
    demonyms: ['Nigerian'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 4],
    trunkZero: true,
    placeholder: '802 123 4567',
  },
  {
    iso: 'KE',
    name: 'Kenya',
    dialCode: '254',
    demonyms: ['Kenyan'],
    minLength: 9,
    maxLength: 9,
    groups: [3, 3, 3],
    trunkZero: true,
    placeholder: '712 345 678',
  },
  {
    iso: 'PH',
    name: 'Philippines',
    dialCode: '63',
    demonyms: ['Filipino', 'Philippine'],
    minLength: 10,
    maxLength: 10,
    groups: [3, 3, 4],
    trunkZero: true,
    placeholder: '917 123 4567',
  },
  {
    iso: 'ID',
    name: 'Indonesia',
    dialCode: '62',
    demonyms: ['Indonesian'],
    minLength: 9,
    maxLength: 12,
    groups: [3, 4, 4],
    trunkZero: true,
    placeholder: '812 3456 7890',
  },
  {
    iso: 'TH',
    name: 'Thailand',
    dialCode: '66',
    demonyms: ['Thai'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 4],
    trunkZero: true,
    placeholder: '81 234 5678',
  },
  {
    iso: 'VN',
    name: 'Vietnam',
    dialCode: '84',
    demonyms: ['Vietnamese'],
    minLength: 9,
    maxLength: 10,
    groups: [3, 3, 3],
    trunkZero: true,
    placeholder: '912 345 678',
  },
  {
    iso: 'CH',
    name: 'Switzerland',
    dialCode: '41',
    demonyms: ['Swiss'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 2, 2],
    trunkZero: true,
    placeholder: '78 123 45 67',
  },
  {
    iso: 'ES',
    name: 'Spain',
    dialCode: '34',
    demonyms: ['Spanish'],
    minLength: 9,
    maxLength: 9,
    groups: [3, 3, 3],
    placeholder: '612 345 678',
  },
  {
    iso: 'IT',
    name: 'Italy',
    dialCode: '39',
    demonyms: ['Italian'],
    minLength: 9,
    maxLength: 10,
    groups: [3, 3, 4],
    placeholder: '312 345 6789',
  },
  {
    iso: 'SE',
    name: 'Sweden',
    dialCode: '46',
    demonyms: ['Swedish'],
    minLength: 9,
    maxLength: 9,
    groups: [2, 3, 2, 2],
    trunkZero: true,
    placeholder: '70 123 45 67',
  },
  {
    iso: 'NO',
    name: 'Norway',
    dialCode: '47',
    demonyms: ['Norwegian'],
    minLength: 8,
    maxLength: 8,
    groups: [3, 2, 3],
    placeholder: '412 34 567',
  },
  {
    iso: 'DK',
    name: 'Denmark',
    dialCode: '45',
    demonyms: ['Danish', 'Dane'],
    minLength: 8,
    maxLength: 8,
    groups: [2, 2, 2, 2],
    placeholder: '20 12 34 56',
  },
  {
    iso: 'BR',
    name: 'Brazil',
    dialCode: '55',
    demonyms: ['Brazilian'],
    minLength: 10,
    maxLength: 11,
    groups: [2, 5, 4],
    placeholder: '11 91234 5678',
  },
  {
    iso: 'MX',
    name: 'Mexico',
    dialCode: '52',
    demonyms: ['Mexican'],
    minLength: 10,
    maxLength: 10,
    groups: [2, 4, 4],
    placeholder: '55 1234 5678',
  },
];

export const DEFAULT_PHONE_COUNTRY: PhoneCountry = PHONE_COUNTRIES[0];

const COUNTRIES_BY_DIAL_CODE_DESC = [...PHONE_COUNTRIES].sort(
  (a, b) => b.dialCode.length - a.dialCode.length,
);

export function getPhoneCountryByIso(iso: string): PhoneCountry {
  const upper = iso.trim().toUpperCase();
  return PHONE_COUNTRIES.find((c) => c.iso === upper) ?? DEFAULT_PHONE_COUNTRY;
}

export function resolveCountryFromNationality(nationality?: string | null): PhoneCountry {
  if (!nationality) return DEFAULT_PHONE_COUNTRY;
  const key = nationality.trim().toLowerCase().replace(/\./g, '');
  if (!key || key === 'none' || key === 'no' || key === 'skip') {
    return DEFAULT_PHONE_COUNTRY;
  }
  const match = PHONE_COUNTRIES.find(
    (c) =>
      c.iso.toLowerCase() === key ||
      c.name.toLowerCase() === key ||
      c.demonyms.some((d) => d.toLowerCase() === key),
  );
  return match ?? DEFAULT_PHONE_COUNTRY;
}

export function parsePastedInternational(
  raw: string,
): { country: PhoneCountry; digits: string } | null {
  const trimmed = raw.trim();
  if (!trimmed.startsWith('+')) return null;
  const allDigits = trimmed.slice(1).replace(/\D/g, '');
  if (!allDigits) return null;
  for (const country of COUNTRIES_BY_DIAL_CODE_DESC) {
    if (allDigits.startsWith(country.dialCode)) {
      const rest = allDigits.slice(country.dialCode.length);
      return { country, digits: normalizeNationalDigits(rest, country) };
    }
  }
  return null;
}

export function normalizeNationalDigits(raw: string, country: PhoneCountry): string {
  let digits = raw.replace(/\D/g, '');
  if (country.trunkZero && digits.length > 1 && digits.startsWith('0')) {
    digits = digits.slice(1);
  }
  return digits.slice(0, country.maxLength);
}

export function formatNationalDigits(digits: string, country: PhoneCountry): string {
  if (!digits) return '';
  const parts: string[] = [];
  let cursor = 0;
  for (const size of country.groups) {
    if (cursor >= digits.length) break;
    parts.push(digits.slice(cursor, cursor + size));
    cursor += size;
  }
  if (cursor < digits.length) {
    parts.push(digits.slice(cursor));
  }
  return parts.join(' ');
}

export function isValidLengthForCountry(digits: string, country: PhoneCountry): boolean {
  if (country.trunkZero && digits === '0') return false;
  return digits.length >= country.minLength && digits.length <= country.maxLength;
}

export function toE164(digits: string, country: PhoneCountry): string {
  return `+${country.dialCode}${digits}`;
}

export function formatInternationalDisplay(digits: string, country: PhoneCountry): string {
  const formatted = formatNationalDigits(digits, country);
  return formatted ? `+${country.dialCode} ${formatted}` : `+${country.dialCode}`;
}

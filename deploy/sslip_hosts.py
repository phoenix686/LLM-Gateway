"""Print sslip.io DNS names for a public IPv4 address; creates no resources."""
import argparse
import ipaddress


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ipv4', help='Public IPv4 address assigned to the VM')
    args = parser.parse_args()
    try:
        address = ipaddress.IPv4Address(args.ipv4)
    except ipaddress.AddressValueError:
        parser.error('Enter a valid IPv4 address')
    if not address.is_global:
        parser.error('Address must be publicly routable')
    for service in ('gateway', 'control', 'refund'):
        print(f'TOMATO_{service.upper()}_HOST={service}.{address}.sslip.io')


if __name__ == '__main__':
    main()

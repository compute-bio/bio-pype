##
# cSpell:word itertools, xopen, fastq, illumina, pype

from itertools import count
from pype.misc import xopen


def fastq(f, n=-1):
    for i in count():
        if i == n:
            break
        else:
            try:
                name = next(f).strip()
                read = next(f).strip()
                sep = next(f).strip()
                qual = next(f).strip()
                yield {
                    'name': name, 'seq': read,
                    'sep': sep, 'qual': qual}
            except EOFError:
                break


def parse_fastq_name_illumina_1_8(line):
    line = line.split(' ')
    line = [item.split(':') for item in line]
    machine_id = line[0][0]
    if machine_id.startswith('@'):
        machine_id = machine_id[1:]
    flowcell_id = line[0][2]
    lane_nr = line[0][3]
    mate_nr = line[1][0]
    index_id = line[1][3]
    return {
        'machine_id': machine_id,
        'flowcell_id': flowcell_id,
        'lane': lane_nr,
        'mate': mate_nr,
        'index': index_id
    }


def parse_fastq_name_illumina_1_4(line):
    line = line.split('#')
    line = [item.split(':') for item in line]
    machine_id = line[0][0]
    if machine_id.startswith('@'):
        machine_id = machine_id[1:]
    flowcell_id = None
    lane_nr = line[0][1]
    index_id, mate_nr = line[1][0].split('/')

    return {
        'machine_id': machine_id,
        'flowcell_id': flowcell_id,
        'lane': lane_nr,
        'mate': mate_nr,
        'index': index_id
    }


def parse_fastq_name_illumina_no_index(line):
    line = line.split(':')
    machine_id = line[0]
    if machine_id.startswith('@'):
        machine_id = machine_id[1:]
    flowcell_id = None
    lane_nr = line[1]
    try:
        index_id, mate_nr = line[4].split('/')
    except ValueError:
        mate_nr = None
    finally:
        index_id = None

    return {
        'machine_id': machine_id,
        'flowcell_id': flowcell_id,
        'lane': lane_nr,
        'mate': mate_nr,
        'index': index_id
    }


def fastq_name_info(fastq_file, n=50000, strict=False):
    reads_info = []
    with xopen(fastq_file, 'rt') as fq:
        fastq_iter = fastq(fq, n)
        for item in fastq_iter:
            try:
                reads_info.append(
                    parse_fastq_name_illumina_1_4(item['name']))
            except IndexError:
                try:
                    reads_info.append(
                        parse_fastq_name_illumina_1_8(item['name']))
                except IndexError:
                    reads_info.append(
                        parse_fastq_name_illumina_no_index(item['name']))
    info = reads_info[0]

    # all_same = True
    # for item in reads_info:
    #     if strict:
    #         if item != info:
    #             all_same = False
    #     else:
    #         if item['machine_id'] != info['machine_id']:
    #             all_same = False
    # if all_same:
    #     return info
    # else:
    #     raise Exception('Unsuccessful fastq parsing')

    return info

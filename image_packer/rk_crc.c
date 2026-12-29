#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

int main(int argc,char **argv) {
    if(argc!=3 || (strcmp(argv[1],"verify") && strcmp(argv[1],"append")))return 2;
    int append=!strcmp(argv[1],"append");
    FILE *f=fopen(argv[2],"rb");if(!f){perror("fopen");return 1;}
    if(fseek(f,0,SEEK_END))return 1;
    long length=ftell(f);if(length<4)return 1;
    if(!append)length-=4;
    rewind(f);
    uint32_t table[256],crc=0;
    for(uint32_t n=0;n<256;n++) {
        uint32_t v=n<<24;
        for(int bit=0;bit<8;bit++)v=v&0x80000000u?(v<<1)^0x04C10DB7u:v<<1;
        table[n]=v;
    }
    unsigned char buffer[65536];long remaining=length;
    while(remaining) {
        size_t want=remaining>(long)sizeof(buffer)?sizeof(buffer):(size_t)remaining;
        size_t got=fread(buffer,1,want,f);if(got!=want)return 1;
        for(size_t i=0;i<got;i++)crc=(crc<<8)^table[((crc>>24)^buffer[i])&255];
        remaining-=got;
    }
    unsigned char bytes[4]={(unsigned char)crc,(unsigned char)(crc>>8),(unsigned char)(crc>>16),(unsigned char)(crc>>24)};
    if(!append) {
        unsigned char stored[4];if(fread(stored,1,4,f)!=4 || memcmp(bytes,stored,4))return 1;
    }
    fclose(f);
    if(append){f=fopen(argv[2],"ab");if(!f)return 1;if(fwrite(bytes,1,4,f)!=4)return 1;fclose(f);}
    printf("RK_CRC_OK=%08x\n",crc);return 0;
}
